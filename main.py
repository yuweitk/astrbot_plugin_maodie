import asyncio
import hashlib
import os
import random
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import aiohttp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register
import astrbot.api.message_components as Comp

from .image_hosting import (
    CosImageHosting,
    from_plugin_config,
    upload_with_fallback,
)

PLUGIN_DIR = os.path.dirname(__file__)
IMAGE_DIR = os.path.join(PLUGIN_DIR, "maodie_img")


@register("astrbot_plugin_maodie", "Jason.Joestar", "发送随机耄耋图片", "1.2.0")
class MyPlugin(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.config = config or {}
        self.image_files = []
        self._hosting = CosImageHosting(from_plugin_config(self.config), tag="maodie")

    async def initialize(self):
        try:
            if os.path.isdir(IMAGE_DIR):
                self.image_files = [
                    f
                    for f in os.listdir(IMAGE_DIR)
                    if os.path.isfile(os.path.join(IMAGE_DIR, f))
                ]
                if not self.image_files:
                    logger.warning(f"插件 'maodie': 在 '{IMAGE_DIR}' 文件夹下未找到图片文件。")
                else:
                    logger.info(f"插件 'maodie': 成功加载 {len(self.image_files)} 张图片。")
            else:
                logger.error(f"插件 'maodie': 图片文件夹 '{IMAGE_DIR}' 不存在或不是一个目录。")
        except Exception as e:
            logger.error(f"插件 'maodie': 初始化时加载图片失败: {e}")

    @staticmethod
    def _media_route(method: str, path: str, **params: Any) -> Any:
        from botpy.http import Route

        class MediaRoute(Route):
            DOMAIN = "api.bot.qq.com"

        return MediaRoute(method, path, **params)

    def _bot_api(self, event: AstrMessageEvent) -> Any:
        bot = getattr(event, "bot", None)
        api = getattr(bot, "api", None)
        if api is None:
            raise RuntimeError("QQ 官方 Bot API 未就绪")
        return api

    async def _upload_image(self, event: AstrMessageEvent, img_path: str) -> tuple[str, str]:
        """QQ 临时素材优先；满额/失败时回退 COS 签名 URL（配置项可关）。"""
        data = Path(img_path).read_bytes()
        suffix = Path(img_path).suffix.lower() or ".jpg"

        async def _qq() -> tuple[str, str]:
            url, image_id = await self._upload_qq_image(event, img_path)
            logger.info("插件 'maodie': 图片已通过 QQ 临时素材通道发送")
            return url, image_id

        return await upload_with_fallback(self._hosting, _qq, data, suffix, tag="maodie")

    async def _upload_qq_image(self, event: AstrMessageEvent, img_path: str) -> tuple[str, str]:
        data = Path(img_path).read_bytes()
        if len(data) > 10 * 1024 * 1024:
            raise RuntimeError("图片超过 10MB")
        suffix = Path(img_path).suffix.lower()
        content_type = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
            ".gif": "image/gif",
        }.get(suffix)
        if content_type is None:
            raise RuntimeError(f"不支持的图片格式：{suffix}")

        http = self._bot_api(event)._http
        md5 = hashlib.md5(data).hexdigest()
        prepare = await http.request(
            self._media_route("POST", "/v2/media-images/prepare"),
            json={
                "file_name": Path(img_path).name,
                "file_size": len(data),
                "content_type": content_type,
                "md5": md5,
                "sha1": hashlib.sha1(data).hexdigest(),
            },
        )
        timeout = aiohttp.ClientTimeout(total=60)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.put(
                prepare["presigned_url"],
                data=data,
                headers={"Content-Type": content_type},
            ) as response:
                if response.status >= 300:
                    raise RuntimeError(f"图片上传失败：HTTP {response.status}")
                etag = str(response.headers.get("ETag") or "").strip('"') or md5
        done = await http.request(
            self._media_route("POST", "/v2/media-images/complete"),
            json={"upload_id": prepare["upload_id"], "md5": etag},
        )
        return str(done["url"]), str(done.get("image_id") or "")

    async def _delete_image(self, event: AstrMessageEvent, image_id: str) -> None:
        """删除临时素材，避免 QQ 素材库 100 张上限被占满。"""
        if not image_id:
            return
        try:
            await self._bot_api(event)._http.request(
                self._media_route(
                    "DELETE",
                    "/v2/media-images/{image_id}/delete",
                    image_id=image_id,
                )
            )
        except Exception as exc:
            logger.warning(f"插件 'maodie': 临时素材 {image_id} 清理失败：{exc}")

    @staticmethod
    def _keyboard() -> dict:
        return {
            "content": {
                "rows": [
                    {
                        "buttons": [
                            {
                                "id": "maodie_again",
                                "render_data": {
                                    "label": "再来一张",
                                    "visited_label": "再来一张",
                                    "style": 1,
                                },
                                "action": {
                                    "type": 2,
                                    "data": "/哈个气",
                                    "enter": True,
                                    "permission": {"type": 2},
                                    "unsupport_tips": "当前 QQ 版本暂不支持此按钮",
                                },
                            }
                        ]
                    }
                ]
            }
        }

    async def _post_with_fallback(self, send_func: Any, **payload: Any) -> None:
        try:
            await send_func(**payload)
            return
        except Exception as exc:
            text = str(exc)
            retryable = (
                "40034027" in text
                or "不能回复消息" in text
                or "msg_id" in text
                or "事件不能回复" in text
            )
            if not retryable:
                raise
        retry_payload = dict(payload)
        retry_payload.pop("msg_id", None)
        retry_payload.pop("event_id", None)
        retry_payload["msg_seq"] = random.randint(1, 10000)
        await send_func(**retry_payload)

    async def _send_markdown_image(self, event: AstrMessageEvent, image_path: str) -> bool:
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if raw is None:
            return False
        try:
            api = self._bot_api(event)
            url, image_id = await self._upload_image(event, image_path)
            width = height = 0
            try:
                from PIL import Image as PILImage

                with PILImage.open(image_path) as img:
                    width, height = img.size
            except Exception:
                pass
            if width:
                height = max(1, int(height * 320 / width))
                width = 320

            uid = str(event.get_sender_id() or "")
            mention = f"<@{uid}>\n\n" if uid else ""
            md_image = f"![耄耋 #{width}px #{height}px]({url})" if width else f"![耄耋]({url})"
            content = f"{mention}### 耄耋来咯~\n\n{md_image}\n\n点下面可以再来一张。"

            group_openid = getattr(raw, "group_openid", None)
            author = getattr(raw, "author", None)
            user_openid = getattr(raw, "user_openid", None) or getattr(
                author, "user_openid", None
            )
            payload: dict[str, Any] = {
                "markdown": {
                    "content": content,
                    "force_verify_image_resource": True,
                },
                "msg_type": 2,
                "msg_seq": random.randint(1, 10000),
                "keyboard": self._keyboard(),
            }
            message_id = str(
                getattr(getattr(event, "message_obj", None), "message_id", None)
                or getattr(raw, "id", None)
                or ""
            )
            if message_id:
                payload["msg_id"] = message_id
            else:
                event_id = str(getattr(raw, "event_id", None) or "")
                if event_id:
                    payload["event_id"] = event_id

            if group_openid:
                await self._post_with_fallback(
                    api.post_group_message, group_openid=group_openid, **payload
                )
            elif user_openid:
                await self._post_with_fallback(
                    api.post_c2c_message, openid=user_openid, **payload
                )
            else:
                if image_id:
                    asyncio.create_task(self._delete_image(event, image_id))
                return False
            if image_id:
                asyncio.create_task(self._delete_image(event, image_id))
            try:
                event._has_send_oper = True
            except Exception:
                pass
            return True
        except Exception as exc:
            if "image_id" in locals() and image_id:
                asyncio.create_task(self._delete_image(event, image_id))
            logger.warning(f"插件 'maodie': Markdown 图文发送失败，回退普通图片: {exc}")
            return False

    @filter.command("哈个气")
    async def send_maodie_image(self, event: AstrMessageEvent):
        if not self.image_files:
            yield event.plain_result("错误：找不到图片文件。请检查插件文件夹。")
            return

        image_path = ""
        try:
            random_image_name = random.choice(self.image_files)
            image_path = os.path.join(IMAGE_DIR, random_image_name)

            if await self._send_markdown_image(event, image_path):
                return

            chain = [
                Comp.Plain("耄耋来咯~"),
                Comp.Image.fromFileSystem(image_path),
            ]
            yield event.chain_result(chain)
        except FileNotFoundError:
            logger.error(f"插件 'maodie': 选择的图片文件 '{image_path}' 未找到。")
            yield event.plain_result("错误：无法找到选定的图片文件。")
        except Exception as e:
            logger.error(f"插件 'maodie': 发送图片时出错: {e}")
            yield event.plain_result("发送图片时发生内部错误。")

    async def terminate(self):
        pass
