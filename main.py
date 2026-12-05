import asyncio
import re

import httpx

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

DEFAULT_BRANCH = "main"
HEX_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
ANSWER_RE = re.compile(r"答案[：:]\s*(.+)", re.DOTALL)


class HashGate(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config

    @staticmethod
    def _text(item: dict, key: str) -> str:
        value = item.get(key, "")
        return value.strip() if isinstance(value, str) else ""

    def _verify_rules(self) -> list[dict]:
        """读取 verify_group，规范化成 {group_id, repo, branch} 列表。"""
        raw = self.config.get("verify_group", [])
        if not isinstance(raw, list):
            return []
        rules = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            group_id = self._text(item, "group_id")
            repo = self._text(item, "repo")
            if not group_id or repo.count("/") != 1:
                logger.warning(f"[hashgate] 跳过无效的验证群配置: {item}")
                continue
            rules.append(
                {
                    "group_id": group_id,
                    "repo": repo,
                    "branch": self._text(item, "branch_name") or DEFAULT_BRANCH,
                }
            )
        return rules

    def _find_rule(self, group_id: str) -> dict | None:
        for rule in self._verify_rules():
            if rule["group_id"] == group_id:
                return rule
        return None

    async def _fetch_latest_hash(self, repo: str, branch: str) -> str | None:
        pat = self.config.get("github_pat", "")
        pat = pat.strip() if isinstance(pat, str) else ""
        url = f"https://api.github.com/repos/{repo}/commits/{branch}"
        headers = {"Accept": "application/vnd.github.v3+json"}
        if pat:
            headers["Authorization"] = f"token {pat}"
        async with httpx.AsyncClient(timeout=10) as client:
            try:
                resp = await client.get(url, headers=headers)
                resp.raise_for_status()
                return resp.json()["sha"]
            except Exception as e:
                logger.warning(f"[hashgate] 获取 {repo}@{branch} 最新 commit 失败: {e}")
                return None

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def on_request(self, event: AstrMessageEvent):
        if event.get_platform_name() != "aiocqhttp":
            return
        if not isinstance(event, AiocqhttpMessageEvent):
            return
        client = event.bot
        raw = event.message_obj.raw_message
        if not isinstance(raw, dict):
            return

        if not (
            raw.get("post_type") == "request"
            and raw.get("request_type") == "group"
            and raw.get("sub_type") == "add"
        ):
            return

        flag = raw.get("flag", "")
        user_id = str(raw.get("user_id", ""))
        nickname = raw.get("nickname", user_id)
        group_id = str(raw.get("group_id", ""))
        comment = raw.get("comment", "").strip()

        rule = self._find_rule(group_id)
        if rule is None:
            return

        logger.info(
            f"[hashgate] 加群申请 user={user_id} nickname={nickname} comment={comment}"
        )

        full_hash = await self._fetch_latest_hash(rule["repo"], rule["branch"])
        if full_hash is None:
            logger.warning("[hashgate] API调用失败，跳过此申请")
            return
        logger.debug(
            f"[hashgate] {rule['repo']}@{rule['branch']} 最新 hash={full_hash}"
        )

        approve = False
        reason = ""

        m = ANSWER_RE.search(comment)
        answer = (m.group(1).strip() if m else comment).strip()

        if HEX_RE.match(answer):
            cl = answer.lower()
            fh = full_hash.lower()
            if cl == fh or cl == fh[: len(cl)]:
                approve = True
                logger.info("[hashgate] 答案校验: 是hex格式，与最新hash匹配，放行")
            else:
                reason = "不知道哪里找的hash捏，去看看最新的提交8"
                logger.info("[hashgate] 答案校验: 是hex格式但与最新hash不匹配，拒绝")
        else:
            reason = "哈希，我要哈希！哈希在哪里？"
            logger.info("[hashgate] 答案校验: 不是hex格式，拒绝")

        if client is None:
            logger.warning("[hashgate] 事件对象中未找到 bot，跳过处理")
            return

        await client.set_group_add_request(
            flag=flag, sub_type="add", approve=approve, reason=reason
        )

        notice = f"有用户{nickname} ({user_id})申请加群\n{'已同意' if approve else '已拒绝'}"

        yield event.plain_result(notice)

        if approve:
            await asyncio.sleep(2.5)
            yield event.plain_result("欢迎喵")

        event.stop_event()
