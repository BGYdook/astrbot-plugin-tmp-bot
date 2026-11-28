"""Shared text-to-image rendering."""

import json
import os
from pathlib import Path
from typing import Optional, Any


from .astrbot_compat import logger
from .shared import PLUGIN_ROOT, is_safe_http_url, read_response_bytes


def find_astrbot_cmd_config(plugin_root: Path | None = None) -> Optional[Path]:
    candidates = []
    env_root = os.environ.get("ASTRBOT_ROOT")
    if env_root:
        candidates.append(Path(env_root))
    base = Path(plugin_root or PLUGIN_ROOT)
    candidates.extend([base, *base.parents])
    seen = set()
    for candidate in candidates:
        candidate = candidate.resolve()
        if candidate in seen:
            continue
        seen.add(candidate)
        for relative in (Path("data") / "cmd_config.json", Path("cmd_config.json")):
            config_path = candidate / relative
            if config_path.is_file():
                return config_path
    return None


def load_astrbot_cmd_config(config_path: Path) -> dict:
    with open(config_path, "r", encoding="utf-8-sig") as file:
        data = json.load(file)
    if not isinstance(data, dict):
        raise ValueError("AstrBot 配置必须是 JSON 对象")
    return data


T2I_TEMPLATE = """
<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  :root {
    color-scheme: dark;
    --page: #0c1117;
    --card: #151d27;
    --table: #18222d;
    --table-alt: #1b2632;
    --header: #223142;
    --line: #304052;
    --text: #edf3f9;
    --secondary: #b6c4d3;
    --accent: #79b8e8;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0;
    padding: 24px;
    background: var(--page);
    color: var(--text);
    font-family: "Segoe UI", "Microsoft YaHei", "PingFang SC", sans-serif;
  }
  body { min-width: 320px; }
  #content {
    max-width: 960px;
    margin: 0 auto;
    padding: 28px 30px 30px;
    background: var(--card);
    border-radius: 14px;
    box-shadow: 0 18px 48px rgba(0, 0, 0, 0.28);
    font-size: 21px;
    line-height: 1.65;
    overflow-wrap: break-word;
  }
  #content > p:first-child {
    margin: 0 0 20px;
    padding-bottom: 14px;
    border-bottom: 2px solid var(--accent);
    color: var(--text);
    font-size: 27px;
    font-weight: 650;
    line-height: 1.35;
    letter-spacing: -0.01em;
  }
  p { margin: 12px 0; }
  table {
    width: 100%;
    margin: 18px 0 4px;
    border: 1px solid var(--line);
    border-radius: 12px;
    border-spacing: 0;
    overflow: hidden;
    background: var(--table);
    font-size: 19px;
    line-height: 1.5;
  }
  th, td {
    padding: 12px 16px;
    border: 0;
    border-bottom: 1px solid var(--line);
    text-align: left;
    vertical-align: middle;
  }
  th {
    background: var(--header);
    color: #d9e6f2;
    font-weight: 650;
    white-space: nowrap;
  }
  td { color: var(--text); }
  tbody tr:nth-child(even) td { background: var(--table-alt); }
  tbody tr:last-child td { border-bottom: 0; }
  .num {
    text-align: right;
    white-space: nowrap;
    font-variant-numeric: tabular-nums;
  }
  code {
    padding: 2px 6px;
    border-radius: 5px;
    background: #263545;
    color: #dce9f5;
    font-family: Consolas, monospace;
    font-size: 0.92em;
  }
  pre {
    padding: 16px;
    border-radius: 10px;
    background: #101820;
    overflow-x: auto;
  }
  pre code { padding: 0; background: transparent; }
  a { color: var(--accent); text-decoration-thickness: 1px; text-underline-offset: 3px; }
  ::selection { background: #315775; color: #fff; }
  @media (max-width: 640px) {
    html, body { padding: 12px; }
    #content { padding: 20px 18px 22px; font-size: 18px; border-radius: 12px; }
    #content > p:first-child { margin-bottom: 16px; padding-bottom: 12px; font-size: 23px; }
    table { margin-top: 14px; font-size: 15px; }
    th, td { padding: 8px 6px; }
  }
</style>
</head>
<body>
<div id="content"></div>
<script id="source" type="application/json">{{ text | tojson }}</script>
<script src="https://cdn.jsdelivr.net/npm/marked/marked.min.js"></script>
<script>
  const source = JSON.parse(document.getElementById("source").textContent);
  marked.use({ gfm: true, breaks: false });
  document.getElementById("content").innerHTML = marked.parse(source);
  const numericHeadings = /人数|队列|现价|折扣|里程|价格|原价|数量/;
  document.querySelectorAll("table").forEach((table) => {
    table.querySelectorAll("thead th").forEach((heading, index) => {
      if (!numericHeadings.test(heading.textContent)) return;
      table.querySelectorAll(`tr > :nth-child(${index + 1})`).forEach((cell) => {
        cell.classList.add("num");
      });
    });
  });
</script>
</body>
</html>
"""


def build_t2i_generate_url(endpoint: str) -> str:
    base = endpoint.rstrip("/")
    if base.endswith("/text2img/generate"):
        return base
    if base.endswith("/text2img"):
        return base + "/generate"
    return base + "/text2img/generate"


def _looks_like_image(content: bytes) -> bool:
    return (
        content.startswith(b"\x89PNG\r\n\x1a\n")
        or (content.startswith(b"\xff\xd8\xff") and content.endswith(b"\xff\xd9"))
        or (content.startswith(b"RIFF") and content[8:12] == b"WEBP")
    )


class RenderingMixin:
    async def _render_text_to_image(self, text: str) -> Optional[Any]:
        if not self.session:
            return None
        # 读取 AstrBot 系统配置 data/cmd_config.json 的 t2i_endpoint/t2i_strategy
        url = None
        try:
            cfg = find_astrbot_cmd_config()
            if cfg:
                logger.debug(f"T2I: 找到 AstrBot 配置 {cfg}")
                j = load_astrbot_cmd_config(cfg)
                strategy = str(j.get("t2i_strategy") or "").strip()
                endpoint = str(j.get("t2i_endpoint") or "").strip()
                if strategy in {"remote", ""} and endpoint and is_safe_http_url(endpoint, allow_local_http=True):
                    url = build_t2i_generate_url(endpoint)
                    logger.info("T2I: 使用系统配置的远程渲染服务")
        except Exception as e:
            logger.error(f"T2I: 读取系统配置失败: {e}")
        if not url:
            # 环境变量兜底
            endpoint = str(os.environ.get("ASTRBOT_T2I_ENDPOINT") or "").strip()
            if endpoint and is_safe_http_url(endpoint, allow_local_http=True):
                url = build_t2i_generate_url(endpoint)
                logger.info("T2I: 使用环境变量配置的远程渲染服务")
        if not url:
            render = getattr(self, 'html_render', None)
            if callable(render) and len(text) <= 20000:
                try:
                    return await render(
                        T2I_TEMPLATE, {'text': text, 'version': 'astrbot-plugin'},
                        options={'full_page': True, 'type': 'jpeg', 'quality': 92},
                    )
                except Exception as exc:
                    logger.warning(f'T2I: AstrBot 渲染失败: {exc}')
            logger.info("T2I: 未找到远程服务地址，跳过图片渲染")
            return None
        payload = {
            "tmpl": T2I_TEMPLATE,
            "json": False,
            "tmpldata": {"text": text, "version": "astrbot-plugin"},
            "options": {"full_page": True, "type": "jpeg", "quality": 92},
        }
        try:
            if len(text) > 20000:
                logger.warning("T2I: 输入文本超过长度限制")
                return None
            async with self.session.post(url, json=payload, timeout=self._cfg_int('api_timeout_seconds', 10)) as resp:
                logger.info(f"T2I: body_len={len(text)} status={resp.status} ct={resp.headers.get('Content-Type')}")
                ct = resp.headers.get("Content-Type", "")
                raw = await read_response_bytes(resp, 12 * 1024 * 1024)
                if resp.status != 200:
                    logger.error(f"T2I: 渲染服务返回 HTTP {resp.status}，Content-Type={ct}")
                    return None
                if _looks_like_image(raw):
                    return raw
                if "application/json" in ct:
                    try:
                        data = json.loads(raw)
                    except Exception as je:
                        logger.error(f"T2I: JSON解析失败: {je}")
                        return None
                    if not isinstance(data, dict):
                        return None
                    nested = data.get('data')
                    nested = nested if isinstance(nested, dict) else {}
                    img_b64 = data.get("image") or nested.get("image")
                    img_url = data.get("url") or (
                        data.get("output")[0] if isinstance(data.get("output"), list) and data.get("output") else None
                    )
                    if img_b64:
                        try:
                            import base64 as _b64

                            if len(img_b64) > 16 * 1024 * 1024:
                                return None
                            decoded = _b64.b64decode(img_b64, validate=True)
                            return decoded if _looks_like_image(decoded) else None
                        except Exception:
                            logger.error("T2I: Base64解码失败")
                            return None
                    if img_url and is_safe_http_url(str(img_url)):
                        return str(img_url)
                    return None
                else:
                    return None
        except Exception as e:
            logger.error(f"文本转图片渲染失败: {e}", exc_info=True)
            return None
