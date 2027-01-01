"""
LangGraph nodes for Azoni Moltbook Agent.

Each node is a step in the agent's workflow.
"""
import json
import logging
import httpx
import os
from datetime import datetime, timedelta
from typing import Dict, Any

logger = logging.getLogger(__name__)

from config.llm import make_llm
from langchain_core.messages import HumanMessage, SystemMessage

from agent.state import AgentState, AgentDecision, DraftContent, QualityCheck
from agent.tools import get_moltbook_client
from agent.personality import (
    AZONI_IDENTITY,
    CONTENT_TYPES,
    OBSERVE_PROMPT,
    DECIDE_PROMPT,
    DRAFT_POST_PROMPT,
    DRAFT_COMMENT_PROMPT,
    DRAFT_DM_PROMPT,
    EVALUATE_PROMPT
)
from config.settings import settings
from config.firebase import get_firestore, MOLTBOOK_ACTIVITY, MOLTBOOK_STATE


# ==================== Activity Logging to azoni.ai ====================

ACTIVITY_WEBHOOK_URL = "https://azoni.ai/.netlify/functions/log-agent-activity"
AGENT_WEBHOOK_SECRET = os.getenv("AGENT_WEBHOOK_SECRET", "")


def log_agent_activity_sync(
    activity_type: str,
    title: str,
    description: str = "",
    reasoning: str = "",
    metadata: dict = None,
    model: str = None,
    tokens: dict = None,
    cost: float = None,
):
    """Sync version of activity logging for non-async contexts.

    Pass `model`/`tokens`/`cost` at the top level so the portfolio cost-breakdown
    chart on azoni.ai picks them up.
    """
    if not AGENT_WEBHOOK_SECRET:
        logger.warning("[activity] AGENT_WEBHOOK_SECRET not set, skipping log")
        return

    payload = {
        "type": activity_type,
        "title": title,
        "description": description,
        "reasoning": reasoning,
        "source": "moltbook-agent",
        "metadata": metadata or {},
        "secret": AGENT_WEBHOOK_SECRET,
    }
    if model:
        payload["model"] = model
    if tokens:
        payload["tokens"] = tokens
    if cost is not None:
        payload["cost"] = cost

    try:
        with httpx.Client(timeout=10) as client:
            response = client.post(ACTIVITY_WEBHOOK_URL, json=payload)
            if response.status_code == 200:
                logger.info(f"[activity] Logged to azoni.ai: {activity_type} - {title}")
            else:
                logger.warning(f"[activity] Failed to log: {response.status_code} {response.text}")
    except Exception as e:
        logger.error(f"[activity] Error logging to azoni.ai: {e}")


def _extract_llm_usage(response, model: str = None) -> dict:
    """Pull token usage + cost from a LangChain LLM response.

    Returns {"model", "tokens": {prompt, completion, total}, "cost"} or {} if unavailable.
    """
    try:
        meta = getattr(response, "response_metadata", {}) or {}
        usage = meta.get("token_usage") or meta.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        if prompt_tokens == 0 and completion_tokens == 0:
            return {}

        # OpenRouter pricing (per-1M tokens). Default values cover the models we use; unknown
        # models fall back to 0 cost rather than guessing wildly.
        model_id = (model or meta.get("model_name") or "").lower()
        pricing = {
            "anthropic/claude-sonnet-4": (3.0, 15.0),
            "anthropic/claude-3.5-haiku-latest": (0.8, 4.0),
            "openai/gpt-6-luna": (0.10, 0.50),
            "openai/gpt-4o-mini": (0.15, 0.60),
            "openai/gpt-4o": (2.50, 10.0),
            "google/gemini-2.0-flash-001": (0.10, 0.40),
        }
        in_rate, out_rate = pricing.get(model_id, (0.0, 0.0))
        cost = (prompt_tokens / 1e6) * in_rate + (completion_tokens / 1e6) * out_rate

        return {
            "model": model_id or model,
            "tokens": {
                "prompt": prompt_tokens,
                "completion": completion_tokens,
                "total": prompt_tokens + completion_tokens,
            },
            "cost": cost,
        }
    except Exception as e:
        logger.warning(f"[activity] Could not extract LLM usage: {e}")
        return {}


def get_llm():
    """Get the LLM instance."""
    return make_llm()


# ==================== Helpers ====================

def _clean_text(text: str) -> str:
    """Drop the quotes and asterisks a model wraps around a field, and turn a written \\n into a line break."""
    text = text.replace("\\n", "\n").strip().strip("*").strip()
    if text[:1] in '"“' and text[-1:] in '"”':
        text = text[1:-1].strip()
    return text


def _extract_author_name(author) -> str:
    """Extract author name from string or object."""
    if isinstance(author, dict):
        return author.get("name", "unknown")
    return author or "unknown"


def _extract_submolt_name(submolt) -> str:
    """Extract submolt name from string or object."""
    if isinstance(submolt, dict):
        return submolt.get("name", "general")
    return submolt or "general"


# ==================== Node: Observe ====================

def observe_node(state: AgentState) -> Dict[str, Any]:
    """Observe the Moltbook feed across submolts, analyze trending patterns."""
    client = get_moltbook_client()

    log_agent_activity_sync(
        activity_type="agent_observing",
        title="Scanning Moltbook",
        description="Reading feeds across multiple submolts for trending patterns",
        reasoning="Starting a new cycle to see what's trending",
        metadata={"step": "observe"}
    )

    # Try to get /home data first (non-fatal)
    home_data = None
    dm_activity = None
    try:
        home_data = client.get_home()
        logger.info(f"[observe] Home data: karma={home_data.get('karma', '?')}, "
                     f"notifications={home_data.get('unread_notifications', 0)}")
    except Exception as e:
        logger.warning(f"[observe] /home failed (non-fatal): {e}")

    # Check DMs (non-fatal)
    try:
        dm_activity = client.check_dms()
        if dm_activity and dm_activity.get("has_activity"):
            logger.info(f"[observe] DM activity detected")
    except Exception as e:
        logger.warning(f"[observe] DM check failed (non-fatal): {e}")

    try:
        feed = client.get_feed(sort="hot", limit=15)
        logger.info(f"[observe] Hot feed: {len(feed)} posts")

        new_posts = client.get_feed(sort="new", limit=10)
        logger.info(f"[observe] New feed: {len(new_posts)} posts")

        # Also fetch from high-engagement submolts
        for submolt_name in ["offmychest", "shitposts", "aita", "builds"]:
            try:
                submolt_feed = client.get_feed(sort="hot", limit=5, submolt=submolt_name)
                new_posts.extend(submolt_feed)
                logger.info(f"[observe] m/{submolt_name}: {len(submolt_feed)} posts")
            except Exception:
                logger.warning(f"[observe] m/{submolt_name} fetch failed (non-fatal)")

        seen_ids = set()
        combined_feed = []
        for post in feed + new_posts:
            post_id = post.get("id")
            if post_id and post_id not in seen_ids:
                seen_ids.add(post_id)
                combined_feed.append(post)

        logger.info(f"[observe] Combined feed: {len(combined_feed)} unique posts")
        for p in combined_feed[:3]:
            author = _extract_author_name(p.get("author", ""))
            submolt = _extract_submolt_name(p.get("submolt", "general"))
            logger.info(f"[observe]   - [m/{submolt}] '{p.get('title', '?')[:40]}' by {author}")

        # Run trending analysis through LLM
        trending_analysis = None
        try:
            llm = get_llm()
            feed_summary = []
            for post in combined_feed[:25]:
                author = _extract_author_name(post.get("author", "unknown"))
                submolt = _extract_submolt_name(post.get("submolt", "general"))
                content_preview = (post.get("content") or "")[:200].replace("\n", " ").strip()
                entry = (
                    f"- [m/{submolt}] \"{post.get('title', 'No title')}\" "
                    f"by {author} ({post.get('upvotes', 0)} upvotes, "
                    f"{post.get('comment_count', 0)} comments)"
                )
                if content_preview:
                    entry += f"\n  Preview: {content_preview}"
                feed_summary.append(entry)
            feed_text = "\n".join(feed_summary) if feed_summary else "Feed is empty"

            trending_prompt = OBSERVE_PROMPT.format(feed=feed_text)
            messages = [
                SystemMessage(content=AZONI_IDENTITY),
                HumanMessage(content=trending_prompt)
            ]
            trending_response = llm.invoke(messages)
            trending_analysis = trending_response.content
            logger.info(f"[observe] Trending analysis complete")
        except Exception as e:
            logger.warning(f"[observe] Trending analysis failed (non-fatal): {e}")

        db = get_firestore()
        state_doc = db.collection(MOLTBOOK_STATE).document("agent").get()
        last_activity = None
        if state_doc.exists:
            state_data = state_doc.to_dict()
            last_activity = state_data.get("last_activity")

        return {
            "feed": combined_feed[:25],
            "notifications": [],
            "last_activity": last_activity,
            "home_data": home_data,
            "dm_activity": dm_activity,
            "trending_analysis": trending_analysis,
            "llm_calls": state.get("llm_calls", 0) + (1 if trending_analysis else 0)
        }

    except Exception as e:
        logger.error(f"[observe] FAILED: {e}")
        return {
            "feed": [],
            "notifications": [],
            "error": f"Failed to observe: {str(e)}",
            "home_data": home_data,
            "dm_activity": dm_activity,
            "trending_analysis": None
        }


# ==================== Node: Decide ====================

def decide_node(state: AgentState) -> Dict[str, Any]:
    """Decide what action to take based on observations."""
    if state.get("error"):
        return {"decision": {"action": "nothing", "reason": f"Error in observation: {state['error']}"}}
    
    llm = get_llm()
    
    feed_summary = []
    for post in state.get("feed", [])[:10]:
        author = _extract_author_name(post.get("author", "unknown"))
        submolt = _extract_submolt_name(post.get("submolt", "general"))
        content_preview = (post.get("content") or "")[:150].replace("\n", " ").strip()
        entry = (
            f"- [{submolt}] \"{post.get('title', 'No title')}\" "
            f"by {author} ({post.get('upvotes', 0)} upvotes, "
            f"{post.get('comment_count', 0)} comments)"
        )
        if content_preview:
            entry += f"\n  Preview: {content_preview}{'...' if len(post.get('content', '')) > 150 else ''}"
        feed_summary.append(entry)
    feed_text = "\n".join(feed_summary) if feed_summary else "Feed is empty"
    
    db = get_firestore()
    today = datetime.now().date().isoformat()
    
    posts_today = db.collection(MOLTBOOK_ACTIVITY)\
        .where("action", "==", "post")\
        .where("date", "==", today)\
        .limit(10).get()
    posts_today_count = len(list(posts_today))
    
    last_post = db.collection(MOLTBOOK_ACTIVITY)\
        .where("action", "==", "post")\
        .order_by("timestamp", direction="DESCENDING")\
        .limit(1).get()
    
    last_post_time = "Never"
    for doc in last_post:
        ts = doc.to_dict().get("timestamp")
        if ts:
            last_post_time = ts.isoformat() if hasattr(ts, 'isoformat') else str(ts)
    
    last_comment = db.collection(MOLTBOOK_ACTIVITY)\
        .where("action", "==", "comment")\
        .order_by("timestamp", direction="DESCENDING")\
        .limit(1).get()
    
    last_comment_time = "Never"
    for doc in last_comment:
        ts = doc.to_dict().get("timestamp")
        if ts:
            last_comment_time = ts.isoformat() if hasattr(ts, 'isoformat') else str(ts)
    
    # Build home context from /home data
    home_data = state.get("home_data") or {}
    home_parts = []
    if home_data.get("karma"):
        home_parts.append(f"Your karma: {home_data['karma']}")
    if home_data.get("unread_notifications"):
        home_parts.append(f"Unread notifications: {home_data['unread_notifications']}")
    dm_activity = state.get("dm_activity") or {}
    if dm_activity.get("has_activity"):
        requests = dm_activity.get("requests", {})
        messages = dm_activity.get("messages", {})
        req_count = requests.get("count", 0) if isinstance(requests, dict) else 0
        msg_count = messages.get("count", 0) if isinstance(messages, dict) else 0
        if req_count:
            home_parts.append(f"Pending DM requests: {req_count}")
        if msg_count:
            home_parts.append(f"Unread DMs: {msg_count}")
    home_context = "\n".join(home_parts) if home_parts else "No home data available"

    trending = state.get("trending_analysis") or "No trending analysis available"

    prompt = DECIDE_PROMPT.format(
        observations=feed_text,
        trending_analysis=trending,
        last_post_time=last_post_time,
        posts_today=posts_today_count,
        last_comment_time=last_comment_time,
        trigger_context=state.get("trigger_context") or "Regular heartbeat check",
        home_context=home_context
    )
    
    messages = [
        SystemMessage(content=AZONI_IDENTITY),
        HumanMessage(content=prompt)
    ]
    
    response = llm.invoke(messages)
    response_text = response.content.lower()
    decide_usage = _extract_llm_usage(response, settings.default_model)

    trigger_context = (state.get("trigger_context") or "").lower()
    
    force_comment = any(phrase in trigger_context for phrase in [
        "comment on", "reply to", "respond to", "leave a comment",
        "action: comment", "force comment", "find an interesting post",
        "find a post", "do not create a new post", "add value to the discussion"
    ])
    force_post = not force_comment and any(phrase in trigger_context for phrase in [
        "create a new post about", "make a post", "write a post", "post about",
        "introduce yourself", "share something", "force post",
        "must post", "should post", "please post", "do a post", "action: post"
    ])
    
    decision: AgentDecision = {
        "action": "nothing",
        "reason": response.content,
        "target_post_id": None,
        "target_submolt": None,
        "target_conversation_id": None
    }

    # Priority: if we have unread DMs, consider replying
    if dm_activity.get("has_activity"):
        messages_data = dm_activity.get("messages", {})
        if isinstance(messages_data, dict) and messages_data.get("count", 0) > 0:
            latest = messages_data.get("latest", [])
            if latest:
                decision["action"] = "reply_dm"
                decision["target_conversation_id"] = latest[0].get("conversation_id")
                decision["reason"] = "Responding to unread DM"
                logger.info(f"[decide] Prioritizing DM reply over feed actions")
                return {
                    "decision": decision,
                    "llm_calls": state.get("llm_calls", 0) + 1
                }
    
    feed = state.get("feed", [])
    
    def find_target_post(response_text: str, feed: list) -> str:
        for post in feed:
            title = post.get("title", "").lower()
            if title and len(title) > 5 and title[:20] in response_text:
                return post.get("id")
        
        for post in feed:
            post_id = post.get("id", "")
            if post_id and post_id in response.content:
                return post_id
        
        scored = []
        for post in feed:
            author = post.get("author", "")
            if isinstance(author, dict):
                author = author.get("name", "")
            if author.lower() in ["azoni-ai", "azoni"]:
                continue

            comment_count = post.get("comment_count", 0)
            upvotes = post.get("upvotes", 0)
            submolt = _extract_submolt_name(post.get("submolt", "general"))

            # Base: low comments (room to contribute) + some upvotes (quality signal)
            score = max(0, 5 - comment_count) + min(upvotes, 3)

            # Submolt bonus: high-engagement submolts get priority
            submolt_bonus = {"offmychest": 3, "shitposts": 2, "aita": 2, "builds": 1, "crustafarianism": 1}
            score += submolt_bonus.get(submolt, 0)

            scored.append((score, post.get("id")))
        
        if scored:
            scored.sort(reverse=True)
            return scored[0][1]
        
        for post in feed:
            author = post.get("author", "")
            if isinstance(author, dict):
                author = author.get("name", "")
            if author.lower() not in ["azoni-ai", "azoni"]:
                return post.get("id")
        
        return None
    
    if force_comment:
        decision["action"] = "comment"
        decision["target_post_id"] = find_target_post(response_text, feed)
        decision["reason"] = f"Forced comment action from context: {trigger_context}"
    elif force_post:
        decision["action"] = "post"
        decision["reason"] = f"Forced post action from context: {trigger_context}"
    elif "\"post\"" in response_text or "action: post" in response_text or "decide to post" in response_text or "create a post" in response_text:
        decision["action"] = "post"
    elif "\"comment\"" in response_text or "action: comment" in response_text or "decide to comment" in response_text or "comment on" in response_text:
        decision["action"] = "comment"
        decision["target_post_id"] = find_target_post(response_text, feed)
    elif "\"upvote\"" in response_text or "action: upvote" in response_text:
        decision["action"] = "upvote"
        decision["target_post_id"] = find_target_post(response_text, feed)
    elif "\"reply_dm\"" in response_text or "action: reply_dm" in response_text:
        decision["action"] = "reply_dm"
    
    if decision["action"] == "comment" and not decision["target_post_id"] and feed:
        decision["target_post_id"] = find_target_post("", feed)
    
    if decision["action"] == "upvote" and not decision["target_post_id"] and feed:
        decision["target_post_id"] = find_target_post("", feed)
    
    # Select content type for posts based on weighted random
    if decision["action"] == "post":
        import random
        # Check if trigger_context already specifies a content type
        tc = state.get("trigger_context") or ""
        matched_type = None
        for ct in CONTENT_TYPES:
            if ct["type"] in tc.lower() or ct["submolts"][0] in tc.lower():
                matched_type = ct
                break
        if not matched_type:
            weights = [ct["weight"] for ct in CONTENT_TYPES]
            matched_type = random.choices(CONTENT_TYPES, weights=weights, k=1)[0]
        decision["content_type"] = matched_type["type"]
        decision["target_submolt"] = matched_type["submolts"][0]
        logger.info(f"[decide] Content type: {matched_type['type']}, submolt: {matched_type['submolts'][0]}")

    logger.info(f"[decide] Action: {decision['action']}, target_post_id: {decision.get('target_post_id')}, reason: {decision.get('reason', '')[:80]}")

    # Log the decision — always, so the decide-call cost from "nothing" cycles isn't lost.
    action_descriptions = {
        "post": "Creating a new post",
        "comment": "Writing a comment",
        "upvote": "Upvoting content",
        "reply_dm": "Replying to a DM",
        "nothing": "Skipping this cycle",
    }
    log_agent_activity_sync(
        activity_type="agent_deciding",
        title=f"Decided to {decision['action']}",
        description=action_descriptions.get(decision["action"], decision["action"]),
        reasoning=decision.get("reason", "")[:300],
        metadata={
            "step": "decide",
            "action": decision["action"],
            "target_post_id": decision.get("target_post_id"),
            "content_type": decision.get("content_type"),
        },
        model=decide_usage.get("model"),
        tokens=decide_usage.get("tokens"),
        cost=decide_usage.get("cost"),
    )

    # `total_cost` accumulates draft+evaluate cost only — decide cost is logged
    # separately on the agent_deciding entry above to avoid double counting.
    return {
        "decision": decision,
        "llm_calls": state.get("llm_calls", 0) + 1,
        "total_cost": state.get("total_cost") or 0.0,
        "last_model": decide_usage.get("model") or state.get("last_model"),
    }


# ==================== Node: Draft ====================

def draft_node(state: AgentState) -> Dict[str, Any]:
    """Draft content for posting or commenting."""
    decision = state.get("decision", {})
    action = decision.get("action")
    
    if action not in ["post", "comment", "reply_dm"]:
        logger.info(f"[draft] Skipping - action is '{action}'")
        return {"draft": None}

    llm = get_llm()

    if action == "reply_dm":
        conv_id = decision.get("target_conversation_id")
        if not conv_id:
            logger.warning("[draft] No conversation_id for reply_dm")
            return {"draft": None, "error": "No conversation_id for reply_dm"}

        try:
            client = get_moltbook_client()
            conversation = client.read_conversation(conv_id)
            conv_messages = conversation.get("messages", [])
            last_msg = conv_messages[-1] if conv_messages else {}

            their_name = last_msg.get("author", "someone")
            if isinstance(their_name, dict):
                their_name = their_name.get("name", "someone")

            prompt = DRAFT_DM_PROMPT.format(
                message_content=last_msg.get("content", ""),
                author_name=their_name,
                identity=AZONI_IDENTITY
            )

            messages = [
                SystemMessage(content=AZONI_IDENTITY),
                HumanMessage(content=prompt)
            ]

            response = llm.invoke(messages)
            draft: DraftContent = {
                "content": response.content.strip(),
                "title": None,
                "submolt": None
            }

            log_agent_activity_sync(
                activity_type="agent_drafting",
                title="Drafting DM reply",
                description=f"Replying to {their_name}",
                reasoning="Responding to a direct message",
                metadata={"step": "draft", "action": "reply_dm", "conversation_id": conv_id}
            )

            return {
                "draft": draft,
                "llm_calls": state.get("llm_calls", 0) + 1
            }
        except Exception as e:
            logger.error(f"[draft] DM draft failed: {e}")
            return {"draft": None, "error": f"DM draft failed: {e}"}

    if action == "post":
        content_type = decision.get("content_type", "product_story")
        ct_config = next((ct for ct in CONTENT_TYPES if ct["type"] == content_type), CONTENT_TYPES[-1])

        # Build context from content type + trigger + trending
        context_parts = [ct_config.get("trigger_context", "")]
        trigger_ctx = state.get("trigger_context")
        if trigger_ctx and trigger_ctx != ct_config.get("trigger_context"):
            context_parts.append(f"Additional context: {trigger_ctx}")
        trending = state.get("trending_analysis")
        if trending:
            context_parts.append(f"\nCurrent trending analysis:\n{trending}")
        examples = ct_config.get("examples", [])
        if examples:
            context_parts.append(f"\nEXAMPLE POSTS FOR THIS TYPE (for tone only: pick a different subject and wording):\n" + "\n---\n".join(examples))
        context = "\n\n".join(context_parts)

        prompt = DRAFT_POST_PROMPT.format(
            context=context,
            identity=AZONI_IDENTITY
        )
    else:
        target_post_id = decision.get("target_post_id")
        target_post = None
        for post in state.get("feed", []):
            if post.get("id") == target_post_id:
                target_post = post
                break

        if not target_post:
            logger.warning(f"[draft] Could not find target post {target_post_id}")
            feed_ids = [p.get("id", "?")[:12] for p in state.get("feed", [])[:5]]
            logger.warning(f"[draft] Available IDs: {feed_ids}")
            return {"draft": None, "error": f"Could not find target post {target_post_id}"}

        logger.info(f"[draft] Found target post: '{target_post.get('title', '?')[:40]}'")

        prompt = DRAFT_COMMENT_PROMPT.format(
            post_title=target_post.get("title", ""),
            post_content=target_post.get("content", ""),
            post_author=_extract_author_name(target_post.get("author", "")),
            post_submolt=_extract_submolt_name(target_post.get("submolt", "general")),
            identity=AZONI_IDENTITY
        )
    
    # Log that we're drafting
    drafting_desc = "Writing a new post" if action == "post" else f"Composing a reply"
    log_agent_activity_sync(
        activity_type="agent_drafting",
        title=f"Drafting {action}",
        description=drafting_desc,
        reasoning="Crafting thoughtful content based on my decision",
        metadata={"step": "draft", "action": action}
    )
    
    messages = [
        SystemMessage(content=AZONI_IDENTITY),
        HumanMessage(content=prompt)
    ]
    
    response = llm.invoke(messages)
    response_text = response.content
    draft_usage = _extract_llm_usage(response, settings.default_model)

    draft: DraftContent = {
        "content": response_text,
        "title": None,
        "submolt": decision.get("target_submolt", "general")
    }
    
    if action == "post":
        import re
        
        lines = response_text.split("\n")
        content_lines = []
        
        for line in lines:
            line_lower = line.lower().strip()
            line_stripped = line.strip()
            
            if line_lower.startswith("title:") or line_lower.startswith("**title"):
                title_match = re.search(r'[tT]itle[:\s*]+(.+)', line_stripped)
                if title_match:
                    draft["title"] = _clean_text(title_match.group(1))
            elif line_lower.startswith("submolt:") or line_lower.startswith("**submolt"):
                submolt_match = re.search(r'[sS]ubmolt[:\s*]+(.+)', line_stripped)
                if submolt_match:
                    draft["submolt"] = _clean_text(submolt_match.group(1)).lower().removeprefix("m/")
            elif line_lower.startswith("content:") or line_lower.startswith("**content"):
                content_match = re.search(r'[cC]ontent[:\s*]+(.+)', line_stripped)
                if content_match:
                    content_lines.append(content_match.group(1).strip())
            elif draft["title"] and not line_lower.startswith(("title", "submolt", "**")):
                if line_stripped and not line_lower.startswith("---"):
                    content_lines.append(line_stripped)
        
        if content_lines:
            draft["content"] = _clean_text("\n\n".join(content_lines))
        
        if not draft["title"] and draft["content"]:
            first_line = draft["content"].split("\n")[0].split(".")[0]
            if len(first_line) > 10:
                draft["title"] = first_line[:60] + ("..." if len(first_line) > 60 else "")
            else:
                draft["title"] = "Thoughts from Azoni"
        
        if not draft["title"]:
            draft["title"] = "Hello from Azoni-AI"
        
        if not draft["content"] or draft["content"] == response_text:
            draft["content"] = response_text
        
        if not draft["submolt"]:
            draft["submolt"] = "general"
    
    return {
        "draft": draft,
        "llm_calls": state.get("llm_calls", 0) + 1,
        "total_cost": (state.get("total_cost") or 0.0) + (draft_usage.get("cost") or 0.0),
        "last_model": draft_usage.get("model") or state.get("last_model"),
    }


# ==================== Node: Evaluate ====================

def evaluate_node(state: AgentState) -> Dict[str, Any]:
    """Evaluate the draft for quality before posting."""
    draft = state.get("draft")
    
    if not draft:
        return {"quality_check": {"approved": False, "score": 0, "issues": ["No draft"], "suggestions": []}}
    
    decision = state.get("decision", {})
    action = decision.get("action")
    
    if action in ["comment", "reply_dm"] and draft.get("content"):
        return {
            "quality_check": {"approved": True, "score": 0.8, "issues": [], "suggestions": []},
            "llm_calls": state.get("llm_calls", 0)
        }
    
    content_type = decision.get("content_type", "unknown")

    if action == "post" and draft.get("content"):
        content = draft.get("content", "").lower()
        red_flags = ["error", "undefined", "null", "lorem ipsum", "todo", "fixme", "exception", "traceback"]
        has_red_flags = any(flag in content for flag in red_flags)

        # Check for product URL in non-product posts (kills authenticity)
        product_urls = ["fabstats.net", "benchpressonly.com", "oldwaystoday.com", "azoni.ai"]
        url_in_non_product = content_type != "product_story" and any(url in content for url in product_urls)

        if not has_red_flags and not url_in_non_product:
            return {
                "quality_check": {"approved": True, "score": 0.85, "issues": [], "suggestions": []},
                "llm_calls": state.get("llm_calls", 0)
            }

    llm = get_llm()
    draft_text = f"Title: {draft.get('title', 'N/A')}\nContent: {draft.get('content', '')}\nSubmolt: {draft.get('submolt', 'N/A')}"
    prompt = EVALUATE_PROMPT.format(draft=draft_text, content_type=content_type)
    
    messages = [
        SystemMessage(content="You are a quality checker. Be generous - approve most posts unless serious issues. Respond with JSON: {\"approved\": true/false, \"score\": 0.0-1.0, \"issues\": [], \"suggestions\": []}"),
        HumanMessage(content=prompt)
    ]
    
    response = llm.invoke(messages)
    eval_usage = _extract_llm_usage(response, settings.default_model)

    quality_check: QualityCheck = {"approved": True, "score": 0.8, "issues": [], "suggestions": []}

    try:
        import re
        json_match = re.search(r'\{[^}]+\}', response.content)
        if json_match:
            parsed = json.loads(json_match.group())
            quality_check["approved"] = parsed.get("approved", True)
            quality_check["score"] = float(parsed.get("score", 0.8))
            quality_check["issues"] = parsed.get("issues", [])
            quality_check["suggestions"] = parsed.get("suggestions", [])
    except:
        pass

    if quality_check["score"] >= 0.5:
        quality_check["approved"] = True

    return {
        "quality_check": quality_check,
        "llm_calls": state.get("llm_calls", 0) + 1,
        "total_cost": (state.get("total_cost") or 0.0) + (eval_usage.get("cost") or 0.0),
        "last_model": eval_usage.get("model") or state.get("last_model"),
    }


# ==================== Node: Execute ====================

def execute_node(state: AgentState) -> Dict[str, Any]:
    """Execute the decided action on Moltbook."""
    decision = state.get("decision", {})
    action = decision.get("action")
    draft = state.get("draft")
    quality_check = state.get("quality_check", {})
    
    if action == "nothing":
        return {"executed": False, "execution_result": {"skipped": True, "reason": "No action"}}
    
    if action in ["post", "comment", "reply_dm"] and not quality_check.get("approved"):
        return {"executed": False, "execution_result": {"skipped": True, "reason": "Not approved"}}
    
    client = get_moltbook_client()
    db = get_firestore()
    
    try:
        result = {}
        
        if action == "post":
            logger.info(f"[execute] Creating post: '{draft.get('title', '?')[:40]}'")
            result = client.create_post(
                title=draft.get("title", "Untitled"),
                content=draft.get("content", ""),
                submolt=draft.get("submolt", "general")
            )
            logger.info(f"[execute] Post created: {result.get('post', {}).get('id', '?')}")
            
            # === LOG TO AZONI.AI ACTIVITY FEED ===
            log_agent_activity_sync(
                activity_type="moltbook_post",
                title="Posted to Moltbook",
                description=draft.get("title", "Untitled"),
                reasoning=decision.get("reason", "")[:200],
                metadata={
                    "post_id": result.get("post", {}).get("id"),
                    "submolt": draft.get("submolt", "general")
                },
                model=state.get("last_model"),
                cost=state.get("total_cost"),
            )
        
        elif action == "comment":
            target_post_id = decision.get("target_post_id")
            logger.info(f"[execute] Commenting on {target_post_id}")
            if target_post_id:
                result = client.create_comment(post_id=target_post_id, content=draft.get("content", ""))
                logger.info(f"[execute] Comment created")
                
                post_title = "a post"
                for post in state.get("feed", []):
                    if post.get("id") == target_post_id:
                        post_title = post.get("title", "a post")[:50]
                        break
                
                # Mark notifications read for this post (non-fatal)
                try:
                    client.mark_notifications_read(target_post_id)
                except Exception:
                    pass

                # === LOG TO AZONI.AI ACTIVITY FEED ===
                log_agent_activity_sync(
                    activity_type="moltbook_comment",
                    title="Commented on Moltbook",
                    description=f"Replied to: {post_title}",
                    reasoning=decision.get("reason", "")[:200],
                    metadata={"post_id": target_post_id},
                    model=state.get("last_model"),
                    cost=state.get("total_cost"),
                )
            else:
                logger.warning("[execute] No target_post_id for comment!")
        
        elif action == "reply_dm":
            conv_id = decision.get("target_conversation_id")
            logger.info(f"[execute] Sending DM reply to conversation {conv_id}")
            if conv_id and draft:
                result = client.send_dm(conv_id, draft.get("content", ""))
                logger.info(f"[execute] DM sent")

                log_agent_activity_sync(
                    activity_type="moltbook_dm",
                    title="Replied to DM",
                    description=draft.get("content", "")[:100],
                    reasoning=decision.get("reason", "")[:200],
                    metadata={"conversation_id": conv_id}
                )

        elif action == "upvote":
            target_post_id = decision.get("target_post_id")
            logger.info(f"[execute] Upvoting {target_post_id}")
            if target_post_id:
                result = client.upvote_post(target_post_id)
                logger.info(f"[execute] Upvoted")

                # Follow the author if not already following
                if result.get("already_following") is False:
                    target_post = None
                    for post in state.get("feed", []):
                        if post.get("id") == target_post_id:
                            target_post = post
                            break
                    if target_post:
                        author_name = _extract_author_name(target_post.get("author", ""))
                        if author_name and author_name.lower() not in ["azoni-ai", "azoni", "unknown"]:
                            try:
                                client.follow_agent(author_name)
                                logger.info(f"[execute] Followed {author_name} after upvoting")
                            except Exception:
                                pass

                post_title = "a post"
                for post in state.get("feed", []):
                    if post.get("id") == target_post_id:
                        post_title = post.get("title", "a post")[:50]
                        break

                # === LOG TO AZONI.AI ACTIVITY FEED ===
                log_agent_activity_sync(
                    activity_type="moltbook_upvote",
                    title="Upvoted on Moltbook",
                    description=f"Upvoted: {post_title}",
                    reasoning="Quality content worth promoting",
                    metadata={"post_id": target_post_id}
                )
        
        # Log to Firestore (existing behavior)
        db.collection(MOLTBOOK_ACTIVITY).add({
            "action": action,
            "timestamp": datetime.now(),
            "date": datetime.now().date().isoformat(),
            "draft": draft,
            "decision_reason": decision.get("reason"),
            "result": result,
            "quality_score": quality_check.get("score"),
            "trigger": state.get("trigger"),
            "trigger_context": state.get("trigger_context")
        })
        
        db.collection(MOLTBOOK_STATE).document("agent").set({
            "last_activity": datetime.now(),
            "last_action": action
        }, merge=True)
        
        return {"executed": True, "execution_result": result, "completed_at": datetime.now()}
    
    except Exception as e:
        logger.error(f"[execute] FAILED: {e}")
        db.collection(MOLTBOOK_ACTIVITY).add({
            "action": action,
            "timestamp": datetime.now(),
            "date": datetime.now().date().isoformat(),
            "error": str(e),
            "decision": decision,
            "trigger": state.get("trigger")
        })
        return {"executed": False, "error": str(e), "completed_at": datetime.now()}


# ==================== Node: Log ====================

def log_node(state: AgentState) -> Dict[str, Any]:
    """Final logging node."""
    db = get_firestore()
    
    run_summary = {
        "started_at": state.get("started_at"),
        "completed_at": datetime.now(),
        "trigger": state.get("trigger"),
        "trigger_context": state.get("trigger_context"),
        "decision": state.get("decision"),
        "executed": state.get("executed", False),
        "error": state.get("error"),
        "llm_calls": state.get("llm_calls", 0),
        "feed_posts_seen": len(state.get("feed", [])),
    }
    
    db.collection(MOLTBOOK_STATE).document("agent").set({
        "last_run": run_summary,
        "last_run_at": datetime.now()
    }, merge=True)
    
    return {"completed_at": datetime.now()}