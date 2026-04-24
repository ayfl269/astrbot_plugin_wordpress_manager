import base64
import re
import time
import uuid
from typing import Any, Dict, Optional
import aiohttp
from pydantic import Field
from pydantic.dataclasses import dataclass

from astrbot.api.all import *
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext
from astrbot.core.message.components import Image

CONFIG_WP_URL = "wordpress_url"
CONFIG_WP_USERNAME = "wordpress_username"
CONFIG_WP_PASSWORD = "wordpress_password"
CONFIG_WP_USER_AGENT = "wordpress_user_agent"
CONFIG_WP_ENABLE_SHUOSHUO = "wordpress_enable_shuoshuo"


def _build_post_payload(
    title: str, content: str, slug: str = "", status: str = "publish", tags: Optional[list] = None
) -> Dict[str, Any]:
    """构建 WordPress REST API 的文章创建/更新请求体"""
    payload: Dict[str, Any] = {
        "title": title or "无标题",
        "content": content or "",
        "status": status,
    }
    if slug and slug.strip():
        payload["slug"] = slug.strip()
    if tags and len(tags) > 0:
        payload["tags"] = tags
    return payload


async def _get_or_create_tag(session: aiohttp.ClientSession, base_url: str, auth_header: str, tag_name: str) -> int:
    """获取或创建标签，返回标签 ID"""
    headers = {
        "Authorization": auth_header,
        "Accept": "application/json",
        "Content-Type": "application/json"
    }
    
    # 1. 先搜索是否已存在该标签
    search_url = f"{base_url}/wp-json/wp/v2/tags?search={tag_name}"
    async with session.get(search_url, headers=headers) as resp:
        if resp.status == 200:
            existing_tags = await resp.json()
            if existing_tags:
                # 找到同名标签，返回 ID
                for tag in existing_tags:
                    if tag.get("name", "").lower() == tag_name.lower():
                        return tag["id"]
    
    # 2. 标签不存在，创建新标签
    create_url = f"{base_url}/wp-json/wp/v2/tags"
    payload = {"name": tag_name}
    async with session.post(create_url, headers=headers, json=payload) as resp:
        if resp.status == 201:
            tag_data = await resp.json()
            return tag_data["id"]
        else:
            raise Exception(f"创建标签失败：{tag_name}")


def _build_comment_payload(post_id: int, content: str, parent_id: int = 0) -> Dict[str, Any]:
    """构建 WordPress REST API 的评论创建请求体"""
    return {
        "post": post_id,
        "content": content,
        "parent": parent_id,
    }


@dataclass
class PublishBlogPostTool(FunctionTool[AstrAgentContext]):
    """在 WordPress 博客上发布一篇新文章。当用户要求发博客、写文章、发布到博客时调用。"""

    plugin: Any = Field(default=None, exclude=True)
    name: str = "publish_blog_post"
    description: str = "在 WordPress 博客上发布一篇新文章。当用户要求发博客、写文章、发布到博客时调用。"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "文章标题。"},
                "content": {"type": "string", "description": "文章正文，支持 Markdown 格式。"},
                "slug": {"type": "string", "description": "可选，URL 路径别名。不填则自动生成。"},
                "status": {"type": "string", "description": "文章状态，publish 表示发布，draft 表示草稿。", "enum": ["publish", "draft"]},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "可选，标签名称列表。标签不存在时会自动创建。"},
            },
            "required": ["title", "content"],
        }
    )

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs
    ) -> ToolExecResult:
        if self.plugin is None:
            return "error: plugin not initialized"
        event = context.context.event
        return await self.plugin._llm_publish_post(
            event,
            title=kwargs.get("title", ""),
            content=kwargs.get("content", ""),
            slug=kwargs.get("slug", ""),
            status=kwargs.get("status", "publish"),
            tags=kwargs.get("tags", []),
        )


@dataclass
class GetBlogCommentsTool(FunctionTool[AstrAgentContext]):
    """获取 WordPress 博客最新的评论列表。当用户问「有什么新评论」「看看评论」时调用。"""

    plugin: Any = Field(default=None, exclude=True)
    name: str = "get_blog_comments"
    description: str = "获取 WordPress 博客最新的评论列表。当用户问「有什么新评论」「看看评论」时调用。"
    parameters: dict = Field(default_factory=lambda: {"type": "object", "properties": {}})

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs
    ) -> ToolExecResult:
        if self.plugin is None:
            return "error: plugin not initialized"
        event = context.context.event
        return await self.plugin._llm_get_comments(event)


@dataclass
class ReplyBlogCommentTool(FunctionTool[AstrAgentContext]):
    """回复 WordPress 博客上的一条评论。当用户要求「回复评论」「回复某条评论」时调用。"""

    plugin: Any = Field(default=None, exclude=True)
    name: str = "reply_blog_comment"
    description: str = "回复 WordPress 博客上的一条评论。当用户要求「回复评论」「回复某条评论」时调用。"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "comment_id": {
                    "type": "integer",
                    "description": "要回复的评论的唯一 ID（从 get_blog_comments 可获取）。",
                },
                "content": {"type": "string", "description": "回复内容。"},
            },
            "required": ["comment_id", "content"],
        }
    )

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs
    ) -> ToolExecResult:
        if self.plugin is None:
            return "error: plugin not initialized"
        event = context.context.event
        return await self.plugin._llm_reply_comment(
            event,
            comment_id=kwargs.get("comment_id", 0),
            content=kwargs.get("content", ""),
        )


@dataclass
class UploadBlogImageTool(FunctionTool[AstrAgentContext]):
    """将指定图片 URL 的图片上传到 WordPress 博客。当用户要求「把这张图发到博客」「上传图片到博客」且提供了图片链接时调用。"""

    plugin: Any = Field(default=None, exclude=True)
    name: str = "upload_blog_image"
    description: str = "将指定图片 URL 的图片上传到 WordPress 博客。当用户要求「把这张图发到博客」「上传图片到博客」且提供了图片链接时调用。"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "image_url": {
                    "type": "string",
                    "description": "图片的完整 URL，需可公网访问。",
                },
            },
            "required": ["image_url"],
        }
    )

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs
    ) -> ToolExecResult:
        if self.plugin is None:
            return "error: plugin not initialized"
        event = context.context.event
        return await self.plugin._llm_upload_image(
            event, image_url=kwargs.get("image_url", "")
        )


@dataclass
class GetBlogPostsTool(FunctionTool[AstrAgentContext]):
    """获取 WordPress 博客的文章列表。当用户问「有什么文章」「列出文章」「查看文章」时调用。"""

    plugin: Any = Field(default=None, exclude=True)
    name: str = "get_blog_posts"
    description: str = "获取 WordPress 博客的文章列表。当用户问「有什么文章」「列出文章」「查看文章」时调用。"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "per_page": {"type": "integer", "description": "每页文章数量，默认 5 篇，最多 100 篇。", "default": 5},
                "status": {"type": "string", "description": "文章状态：publish（已发布）、draft（草稿）、any（全部），默认 publish。", "enum": ["publish", "draft", "any"], "default": "publish"},
            },
        }
    )

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs
    ) -> ToolExecResult:
        if self.plugin is None:
            return "error: plugin not initialized"
        event = context.context.event
        return await self.plugin._llm_get_posts(
            event,
            per_page=kwargs.get("per_page", 5),
            status=kwargs.get("status", "publish"),
        )


@dataclass
class GetBlogPostTool(FunctionTool[AstrAgentContext]):
    """获取 WordPress 博客的指定文章详情。当用户问「查看某篇文章」「获取文章内容」「读取文章」时调用。"""

    plugin: Any = Field(default=None, exclude=True)
    name: str = "get_blog_post"
    description: str = "获取 WordPress 博客的指定文章详情。当用户问「查看某篇文章」「获取文章内容」「读取文章」时调用。"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "post_id": {"type": "integer", "description": "要获取的文章 ID。"},
            },
            "required": ["post_id"],
        }
    )

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs
    ) -> ToolExecResult:
        if self.plugin is None:
            return "error: plugin not initialized"
        event = context.context.event
        return await self.plugin._llm_get_post(
            event,
            post_id=kwargs.get("post_id", 0),
        )


@dataclass
class UpdateBlogPostTool(FunctionTool[AstrAgentContext]):
    """更新 WordPress 博客的现有文章。当用户要求「修改文章」「更新文章」「编辑文章」时调用。"""

    plugin: Any = Field(default=None, exclude=True)
    name: str = "update_blog_post"
    description: str = "更新 WordPress 博客的现有文章。当用户要求「修改文章」「更新文章」「编辑文章」时调用。"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "post_id": {"type": "integer", "description": "要更新的文章 ID。"},
                "title": {"type": "string", "description": "可选，新的文章标题。"},
                "content": {"type": "string", "description": "可选，新的文章内容。"},
                "status": {"type": "string", "description": "可选，文章状态。", "enum": ["publish", "draft"]},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "可选，新的标签列表。"},
            },
            "required": ["post_id"],
        }
    )

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs
    ) -> ToolExecResult:
        if self.plugin is None:
            return "error: plugin not initialized"
        event = context.context.event
        return await self.plugin._llm_update_post(
            event,
            post_id=kwargs.get("post_id", 0),
            title=kwargs.get("title", ""),
            content=kwargs.get("content", ""),
            status=kwargs.get("status", ""),
            tags=kwargs.get("tags", []),
        )


@dataclass
class PublishShuoshuoTool(FunctionTool[AstrAgentContext]):
    """发布一条新的说说（Argon 主题特有功能）。当用户要求「发说说」「发表说说」「写说说」时调用。"""

    plugin: Any = Field(default=None, exclude=True)
    name: str = "publish_shuoshuo"
    description: str = "发布一条新的说说（Argon 主题特有功能）。当用户要求「发说说」「发表说说」「写说说」时调用。"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "说说的内容。"},
                "title": {"type": "string", "description": "可选，说说的标题（可选，不填则自动生成）。"},
            },
            "required": ["content"],
        }
    )

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs
    ) -> ToolExecResult:
        if self.plugin is None:
            return "error: plugin not initialized"
        event = context.context.event
        return await self.plugin._llm_publish_shuoshuo(
            event,
            content=kwargs.get("content", ""),
            title=kwargs.get("title", ""),
        )


@register(
    "astrbot_plugin_wordpress_manager",
    "CAN",
    "WordPress 博客管理插件",
    "1.0.0",
    "https://github.com/"
)
class WordPressManager(Star):
    def __init__(self, context: Context, config: Dict[str, Any]):
        super().__init__(context)
        
        self.config = config or {}
        raw_url = self.config.get(CONFIG_WP_URL, "")
        self.base_url = raw_url.rstrip("/") if raw_url else ""
        self.username = self.config.get(CONFIG_WP_USERNAME, "")
        self.password = self.config.get(CONFIG_WP_PASSWORD, "")
        self.user_agent = self.config.get(CONFIG_WP_USER_AGENT, "")
        self.enable_shuoshuo = self.config.get(CONFIG_WP_ENABLE_SHUOSHUO, False)
        
        if not self.base_url or not self.username or not self.password:
            logger.warning("配置缺失！请在 Web 面板或 _conf_schema.json 中填写 URL、用户名和应用密码。")
        
        # 根据配置决定是否注册说说相关的 LLM 工具
        llm_tools = [
            PublishBlogPostTool(plugin=self),
            GetBlogCommentsTool(plugin=self),
            ReplyBlogCommentTool(plugin=self),
            UploadBlogImageTool(plugin=self),
            GetBlogPostsTool(plugin=self),
            GetBlogPostTool(plugin=self),
            UpdateBlogPostTool(plugin=self),
        ]
        
        if self.enable_shuoshuo:
            logger.info("说说功能已启用（Argon 主题）")
            llm_tools.append(PublishShuoshuoTool(plugin=self))
        else:
            logger.info("说说功能未启用（如使用 Argon 主题，请在配置中启用）")
        
        self.context.add_llm_tools(*llm_tools)

    async def _request(self, method: str, endpoint: str, json_data: Optional[dict] = None, file_data: Optional[bytes] = None, filename: Optional[str] = None) -> dict:
        """异步请求 WordPress REST API"""
        if not self.base_url or not self.username or not self.password:
            return {"error": "配置未填写", "details": "请在 AstrBot 设置中配置 WordPress URL、用户名和应用密码"}

        url = f"{self.base_url}{endpoint}"
        
        auth_str = f"{self.username}:{self.password}"
        auth_header = f"Basic {base64.b64encode(auth_str.encode()).decode()}"
        
        headers = {
            "Authorization": auth_header,
            "Accept": "application/json"
        }
        
        # 添加自定义 User-Agent
        if self.user_agent and self.user_agent.strip():
            headers["User-Agent"] = self.user_agent.strip()

        try:
            async with aiohttp.ClientSession() as session:
                req_headers = dict(headers)
                req_kw: Dict[str, Any] = {"method": method, "url": url, "headers": req_headers}
                
                if file_data is not None and filename:
                    form_data = aiohttp.FormData()
                    form_data.add_field("file", file_data, filename=filename, content_type="image/jpeg")
                    req_kw["data"] = form_data
                elif json_data is not None:
                    req_headers["Content-Type"] = "application/json"
                    req_kw["json"] = json_data
                
                async with session.request(**req_kw) as resp:
                    text = await resp.text()
                    if resp.status >= 400:
                        logger.warning("API Error %s: %s", resp.status, text[:100])
                        return {"error": f"API Error {resp.status}", "details": text[:200]}
                    try:
                        return json.loads(text) if text.strip() else {}
                    except ValueError:
                        logger.warning("Invalid JSON response: %s", text[:100])
                        return {"error": "响应非 JSON", "details": text[:200]}
        except Exception as e:
            logger.exception("网络请求异常：%s", e)
            return {"error": "网络请求异常", "details": str(e)}

    async def _process_tags(self, tag_names: list) -> list:
        """处理标签名称列表，返回标签 ID 列表（自动创建不存在的标签）"""
        if not tag_names or len(tag_names) == 0:
            return []
        
        auth_str = f"{self.username}:{self.password}"
        auth_header = f"Basic {base64.b64encode(auth_str.encode()).decode()}"
        
        tag_ids = []
        async with aiohttp.ClientSession() as session:
            for tag_name in tag_names:
                try:
                    tag_id = await _get_or_create_tag(session, self.base_url, auth_header, tag_name.strip())
                    tag_ids.append(tag_id)
                except Exception as e:
                    logger.warning(f"处理标签 '{tag_name}' 失败：%s", e)
        
        return tag_ids

    async def _get_comments(self, per_page: int = 5) -> dict:
        """获取最新评论"""
        endpoint = f"/wp-json/wp/v2/comments?per_page={per_page}&orderby=date&order=desc"
        return await self._request("GET", endpoint)

    async def _get_posts(self, per_page: int = 5, status: str = "publish") -> dict:
        """获取文章列表"""
        endpoint = f"/wp-json/wp/v2/posts?per_page={per_page}&status={status}&orderby=date&order=desc"
        return await self._request("GET", endpoint)

    async def _get_post(self, post_id: int) -> dict:
        """获取单篇文章（包括说说）"""
        # 先尝试作为普通文章获取
        result = await self._request("GET", f"/wp-json/wp/v2/posts/{post_id}")
        if result and "error" not in result:
            return result
        
        # 如果失败，尝试作为说说获取
        result = await self._request("GET", f"/wp-json/wp/v2/shuoshuo/{post_id}")
        if result and "error" not in result:
            return result
        
        # 最后尝试作为页面获取
        return await self._request("GET", f"/wp-json/wp/v2/pages/{post_id}")
    
    async def _get_tag_names(self, tag_ids: list) -> list:
        """根据标签 ID 列表获取标签名称"""
        if not tag_ids:
            return []
        
        tag_names = []
        for tag_id in tag_ids:
            result = await self._request("GET", f"/wp-json/wp/v2/tags/{tag_id}")
            if result and "error" not in result:
                name = result.get("name", f"Tag-{tag_id}")
                tag_names.append(name)
            else:
                tag_names.append(f"Tag-{tag_id}")
        
        return tag_names

    async def _update_post(self, post_id: int, title: Optional[str] = None, content: Optional[str] = None, 
                           status: Optional[str] = None, tags: Optional[list] = None) -> dict:
        """更新文章"""
        payload = {}
        if title is not None:
            payload["title"] = title
        if content is not None:
            payload["content"] = content
        if status is not None:
            payload["status"] = status
        if tags is not None:
            payload["tags"] = tags
        
        if not payload:
            return {"error": "未提供要更新的内容"}
        
        return await self._request("POST", f"/wp-json/wp/v2/posts/{post_id}", json_data=payload)

    async def _publish_shuoshuo(self, content: str, title: str = "") -> dict:
        """发布说说"""
        if not title:
            title = f"说说_{int(time.time())}"
        
        payload = {
            "title": title,
            "content": content,
            "status": "publish",
            "type": "shuoshuo",
        }
        return await self._request("POST", "/wp-json/wp/v2/shuoshuo", json_data=payload)

    async def _publish_post(self, title: str, content: str, slug: str = "", status: str = "publish", tags: Optional[list] = None) -> dict:
        """发布文章"""
        payload = _build_post_payload(title, content, slug, status, tags)
        return await self._request("POST", "/wp-json/wp/v2/posts", json_data=payload)

    async def _reply_comment(self, post_id: int, content: str, parent_id: int = 0) -> dict:
        """回复评论"""
        payload = _build_comment_payload(post_id, content, parent_id)
        return await self._request("POST", "/wp-json/wp/v2/comments", json_data=payload)

    @command("publish_blog_post")
    async def publish_post(self, event: AstrMessageEvent, title: str, content: str, slug: Optional[str] = None, status: str = "publish", tags: Optional[str] = None):
        """
        发布一篇新的博客文章。
        Args:
            title (str): 文章标题
            content (str): 文章正文（Markdown 格式）
            slug (str): (可选) URL 路径别名
            status (str): 文章状态，publish 表示发布，draft 表示草稿
            tags (str): (可选) 标签名称列表，逗号分隔，如 Python,AI,教程
        """
        if not slug:
            slug = f"post-{int(time.time())}"
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", slug).strip("-") or f"post-{int(time.time())}"
        
        # 解析标签名称
        tag_names = None
        if tags:
            tag_names = [t.strip() for t in tags.split(",") if t.strip()]
        
        # 处理标签（自动创建或获取 ID）
        tag_ids = []
        if tag_names and len(tag_names) > 0:
            tag_ids = await self._process_tags(tag_names)
            if not tag_ids:
                yield event.plain_result("标签处理失败，但文章仍将发布")
        
        res = await self._publish_post(title=title, content=content, slug=slug, status=status, tags=tag_ids)
        
        if "error" in res:
            yield event.plain_result(f"发布失败：{res.get('details', '未知错误')}")
            return
        
        post_id = res.get("id")
        post_link = res.get("link", f"{self.base_url}/?p={post_id}")
        post_status = res.get("status", "unknown")
        
        status_text = "发布成功" if post_status == "publish" else "已保存为草稿"
        yield event.plain_result(f"{status_text}！\n文章标题：{title}\n链接：{post_link}")

    @command("get_blog_comments")
    async def get_comments(self, event: AstrMessageEvent):
        """获取博客最新的评论列表"""
        
        res = await self._get_comments(per_page=5)

        if "error" in res:
            yield event.plain_result(f"获取失败：{res['error']}")
            return

        if not res:
            yield event.plain_result("暂无新评论。")
            return

        msg_list = ["最新 5 条评论："]
        for item in res:
            c_id = item.get("id")
            c_author_name = item.get("author_name", "匿名用户")
            c_content = item.get("content", {}).get("rendered", "无内容")
            c_post = item.get("post")
            c_date = item.get("date", "")
            
            c_content = re.sub(r"<[^>]+>", "", c_content)
            if len(c_content) > 50:
                c_content = c_content[:50] + "..."
            
            # 判断评论类型（文章/页面/说说）
            source_type = "文章"  # 默认显示为文章
            try:
                post_info = await self._get_post(c_post)
                logger.debug(f"文章 {c_post} 信息：{post_info}")
                if post_info and "error" not in post_info:
                    post_type = post_info.get("type", "post")
                    logger.debug(f"文章 {c_post} 类型：{post_type}")
                    if post_type == "shuoshuo":
                        source_type = "说说"
                    elif post_type == "page":
                        source_type = "页面"
                    else:
                        source_type = "文章"
                else:
                    logger.warning(f"获取文章 {c_post} 信息失败或返回错误：{post_info}")
            except Exception as e:
                logger.warning(f"获取文章 {c_post} 信息时发生异常：{e}")
                pass  # 如果获取失败，保持默认显示
            
            msg_list.append(f"--------------\n👤 {c_author_name}: {c_content}\n🆔 ID: {c_id}\n{source_type} ID: {c_post}")

        msg_list.append("\n让 AI 回复：'帮我回复评论 [ID] 内容...'")
        yield event.plain_result("\n".join(msg_list))

    @command("get_blog_post")
    async def get_post(self, event: AstrMessageEvent, post_id: int):
        """
        获取单篇文章详情。
        Args:
            post_id (int): 文章 ID
        """
        res = await self._get_post(post_id)

        if "error" in res:
            yield event.plain_result(f"❌ 获取失败：{res['error']}")
            return

        # 提取文章信息
        title = res.get("title", {}).get("rendered", "无标题")
        content = res.get("content", {}).get("rendered", "")
        status = res.get("status", "unknown")
        post_type = res.get("type", "post")
        post_date = res.get("date", "")
        post_link = res.get("link", "")
        tag_ids = res.get("tags", [])
        
        # 清理 HTML 标签
        title = re.sub(r"<[^>]+>", "", title)
        content = re.sub(r"<[^>]+>", "", content)
        
        # 清理多余换行符和空白字符
        content = re.sub(r'\n\s*\n', '\n\n', content)
        content = ' '.join(content.split())
        
        # 获取标签名称
        tag_names = await self._get_tag_names(tag_ids)
        
        # 类型标识
        type_name = "说说" if post_type == "shuoshuo" else "文章"
        
        # 标签列表
        tags_text = ""
        if tag_names and len(tag_names) > 0:
            tags_text = f"\n标签：{', '.join(tag_names)}"
        
        msg = f"{type_name}详情：\n标题：{title}\nID: {post_id}\n日期：{post_date}\n状态：{status}\n内容：{content}\n链接：{post_link}{tags_text}"
        
        yield event.plain_result(msg)

    @command("reply_blog_comment")
    async def reply_comment(self, event: AstrMessageEvent, comment_id: int, content: str):
        """
        回复博客评论
        Args:
            comment_id (int): 评论的唯一 ID
            content (str): 回复内容
        """
        info_url = f"/wp-json/wp/v2/comments/{comment_id}"
        info_res = await self._request("GET", info_url)
        
        if "error" in info_res:
            yield event.plain_result(f"找不到原评论 (ID: {comment_id})")
            return
            
        post_id = info_res.get("post")
        if not post_id:
            yield event.plain_result("无法解析原评论所属文章，回复失败。")
            return

        res = await self._reply_comment(post_id=post_id, content=content, parent_id=comment_id)
        
        if "error" in res:
            yield event.plain_result(f"回复失败：{res.get('details', '未知错误')}")
        else:
            yield event.plain_result(f"回复成功！")

    @command("publish_shuoshuo")
    async def publish_shuoshuo(self, event: AstrMessageEvent, content: str, title: Optional[str] = None):
        """
        发布一条说说。
        Args:
            content (str): 说说的内容
            title (str): (可选) 说说的标题
        """
        if not self.enable_shuoshuo:
            yield event.plain_result("说说功能未启用。请在插件配置中启用「说说功能」后再使用。（仅 Argon 主题支持）")
            return
        
        if not title:
            title = f"说说_{int(time.time())}"
        
        res = await self._publish_shuoshuo(content=content, title=title)
        
        if "error" in res:
            yield event.plain_result(f"发布失败：{res.get('details', '未知错误')}")
            return
        
        shuoshuo_id = res.get("id")
        shuoshuo_link = res.get("link", "")
        yield event.plain_result(f"说说发布成功！\n链接：{shuoshuo_link}")

    @command("get_blog_posts")
    async def get_posts(self, event: AstrMessageEvent, per_page: int = 5, status: str = "publish"):
        """
        获取博客文章列表。
        Args:
            per_page (int): 每页文章数量，默认 5
            status (str): 文章状态，publish（已发布）、draft（草稿）、any（全部）
        """
        res = await self._get_posts(per_page=per_page, status=status)

        if "error" in res:
            yield event.plain_result(f"获取失败：{res['error']}")
            return

        if not res:
            yield event.plain_result("暂无文章。")
            return

        msg_list = [f"最新 {len(res)} 篇文章："]
        for item in res:
            post_id = item.get("id")
            post_title = item.get("title", {}).get("rendered", "无标题")
            post_status = item.get("status", "unknown")
            post_date = item.get("date", "")
            post_link = item.get("link", "")
            
            # 清理标题中的 HTML
            post_title = re.sub(r"<[^>]+>", "", post_title)
            
            status_emoji = "已发布" if post_status == "publish" else "草稿中"
            msg_list.append(f"--------------\n{status_emoji} {post_title}\nID: {post_id}\n日期：{post_date}\n链接：{post_link}")

        msg_list.append("\n更新文章请说：'帮我更新文章 [ID]，内容为...'")
        yield event.plain_result("\n".join(msg_list))

    @command("update_blog_post")
    async def update_post(self, event: AstrMessageEvent, post_id: int, title: Optional[str] = None, 
                          content: Optional[str] = None, status: Optional[str] = None, tags: Optional[str] = None):
        """
        更新博客文章。
        Args:
            post_id (int): 文章 ID
            title (str): (可选) 新的标题
            content (str): (可选) 新的内容
            status (str): (可选) 文章状态
            tags (str): (可选) 标签名称列表，逗号分隔
        """
        # 解析标签
        tag_ids = []
        if tags:
            tag_names = [t.strip() for t in tags.split(",") if t.strip()]
            if tag_names:
                tag_ids = await self._process_tags(tag_names)
        
        res = await self._update_post(
            post_id=post_id,
            title=title,
            content=content,
            status=status,
            tags=tag_ids if tags else None
        )
        
        if "error" in res:
            yield event.plain_result(f"更新失败：{res.get('details', '未知错误')}")
            return
        
        post_link = res.get("link", "")
        yield event.plain_result(f"更新成功！\n链接：{post_link}")

    async def _llm_publish_post(
        self,
        event: AstrMessageEvent,
        title: str,
        content: str,
        slug: str = "",
        status: str = "publish",
        tags: Optional[list] = None,
    ) -> str:
        slug = slug.strip() if slug else f"post-{int(time.time())}"
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", slug).strip("-") or f"post-{int(time.time())}"
        
        # 处理标签（自动创建或获取 ID）
        tag_ids = []
        if tags and len(tags) > 0:
            tag_ids = await self._process_tags(tags)
        
        res = await self._publish_post(title=title, content=content, slug=slug, status=status, tags=tag_ids)
        
        if "error" in res:
            return f"发布失败：{res.get('details', '未知错误')}"
        
        post_id = res.get("id")
        post_link = res.get("link", f"{self.base_url}/?p={post_id}")
        post_status = res.get("status", "unknown")
        
        status_text = "发布成功" if post_status == "publish" else "已保存为草稿"
        return f"{status_text}。文章标题：{title}，链接：{post_link}"

    async def _llm_get_post(
        self,
        event: AstrMessageEvent,
        post_id: int,
    ) -> str:
        res = await self._get_post(post_id)
        
        if "error" in res:
            return f"获取失败：{res['error']}"
        
        # 提取文章信息
        title = res.get("title", {}).get("rendered", "无标题")
        content = res.get("content", {}).get("rendered", "")
        status = res.get("status", "unknown")
        post_type = res.get("type", "post")
        post_date = res.get("date", "")
        post_link = res.get("link", "")
        tag_ids = res.get("tags", [])
        
        # 清理 HTML 标签
        title = re.sub(r"<[^>]+>", "", title)
        content = re.sub(r"<[^>]+>", "", content)
        
        # 清理多余换行符和空白字符
        content = re.sub(r'\n\s*\n', '\n\n', content)
        content = ' '.join(content.split())
        
        # 获取标签名称
        tag_names = await self._get_tag_names(tag_ids)
        
        # 类型标识
        type_name = "说说" if post_type == "shuoshuo" else "文章"
        
        # 标签列表
        tags_text = ""
        if tag_names and len(tag_names) > 0:
            tags_text = f", 标签：{', '.join(tag_names)}"
        
        return f"{type_name} 标题：{title}, ID: {post_id}, 日期：{post_date}, 状态：{status}, 内容：{content}{tags_text}. 链接：{post_link}"

    async def _llm_get_comments(self, event: AstrMessageEvent) -> str:
        res = await self._get_comments(per_page=5)
        
        if "error" in res:
            return f"获取失败：{res['error']}"
        
        if not res:
            return "暂无新评论。"
        
        lines = ["最新 5 条评论："]
        for item in res:
            c_id = item.get("id")
            c_author_name = item.get("author_name", "匿名用户")
            c_content = item.get("content", {}).get("rendered", "无内容")
            c_content = re.sub(r"<[^>]+>", "", c_content)
            if len(c_content) > 50:
                c_content = c_content[:50] + "..."
            lines.append(f"用户 {c_author_name}: {c_content}，评论 ID: {c_id}")
        return "\n".join(lines)

    async def _llm_reply_comment(
        self,
        event: AstrMessageEvent,
        comment_id: int,
        content: str,
    ) -> str:
        info_url = f"/wp-json/wp/v2/comments/{comment_id}"
        info_res = await self._request("GET", info_url)
        
        if "error" in info_res:
            return f"找不到原评论 (ID: {comment_id})"
        
        post_id = info_res.get("post")
        if not post_id:
            return "无法解析原评论所属文章，回复失败。"
        
        res = await self._reply_comment(post_id=post_id, content=content, parent_id=comment_id)
        
        if "error" in res:
            return f"回复失败：{res.get('details', '未知错误')}"
        return "回复成功。"

    async def _llm_publish_shuoshuo(
        self,
        event: AstrMessageEvent,
        content: str,
        title: str = "",
    ) -> str:
        if not title:
            title = f"说说_{int(time.time())}"
        
        res = await self._publish_shuoshuo(content=content, title=title)
        
        if "error" in res:
            return f"发布失败：{res.get('details', '未知错误')}"
        
        shuoshuo_link = res.get("link", "")
        return f"说说发布成功。链接：{shuoshuo_link}"

    async def _llm_upload_image(
        self,
        event: AstrMessageEvent,
        per_page: int = 5,
        status: str = "publish",
    ) -> str:
        res = await self._get_posts(per_page=per_page, status=status)
        
        if "error" in res:
            return f"获取失败：{res['error']}"
        
        if not res:
            return "暂无文章。"
        
        lines = [f"最新 {len(res)} 篇文章："]
        for item in res:
            post_id = item.get("id")
            post_title = item.get("title", {}).get("rendered", "无标题")
            post_title = re.sub(r"<[^>]+>", "", post_title)
            post_status = item.get("status", "unknown")
            post_date = item.get("date", "")
            status_text = "已发布" if post_status == "publish" else "草稿"
            lines.append(f"标题：{post_title}，ID: {post_id}，日期：{post_date}，状态：{status_text}")
        return "\n".join(lines)

    async def _llm_update_post(
        self,
        event: AstrMessageEvent,
        post_id: int,
        title: str = "",
        content: str = "",
        status: str = "",
        tags: Optional[list] = None,
    ) -> str:
        # 处理标签
        tag_ids = []
        if tags and len(tags) > 0:
            tag_ids = await self._process_tags(tags)
        
        res = await self._update_post(
            post_id=post_id,
            title=title if title else None,
            content=content if content else None,
            status=status if status else None,
            tags=tag_ids if tags else None,
        )
        
        if "error" in res:
            return f"更新失败：{res.get('details', '未知错误')}"
        
        post_link = res.get("link", "")
        return f"更新成功。链接：{post_link}"

    async def _llm_upload_image(
        self,
        event: AstrMessageEvent,
        image_url: str,
    ) -> str:
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(image_url) as resp:
                    if resp.status != 200:
                        return "无法下载图片源文件。"
                    img_bytes = await resp.read()
        except Exception as e:
            return f"下载异常：{e}"
        
        file_name = f"upload_{int(time.time())}.jpg"
        res = await self._request(
            "POST", "/wp-json/wp/v2/media", file_data=img_bytes, filename=file_name
        )
        
        if "error" in res:
            return f"上传 WordPress 失败：{res.get('details', '未知错误')}"
        
        media_link = res.get("link", "")
        return f"上传成功，链接：{media_link}"

    @command("upload_blog_image")
    async def upload_image(self, event: AstrMessageEvent):
        """
        上传图片到博客。
        """
        target_img_url = None
        
        for component in event.message_obj.message:
            if isinstance(component, Image):
                target_img_url = component.url
                break
        
        if not target_img_url:
            yield event.plain_result("请发送包含图片的指令。")
            return

        yield event.plain_result("正在下载并上传...")

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(target_img_url) as resp:
                    if resp.status != 200:
                        yield event.plain_result("无法下载图片源文件。")
                        return
                    img_bytes = await resp.read()
        except Exception as e:
            yield event.plain_result(f"下载异常：{e}")
            return

        file_name = f"upload_{int(time.time())}.jpg"
        res = await self._request("POST", "/wp-json/wp/v2/media", file_data=img_bytes, filename=file_name)

        if "error" in res:
            yield event.plain_result(f"上传 WordPress 失败：{res.get('details', '未知错误')}")
        else:
            media_url = res.get("source_url", res.get("link", ""))
            yield event.plain_result(f"上传成功！\nURL: {media_url}")
