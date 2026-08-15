#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
batch_verify.py - 批量核对 "AI 生成使用场景图" 与 "实物图" 的产品一致性。

检查清单来自 gooseworks-ai/goose-skills 的 verify-product-image skill：
  - 产品形状/比例/部件数量
  - 颜色（机身、包装、可见内容物）
  - 标签文字是否乱码
  - logo 是否正确、不变形
  - 场景与光影是否合理、无严重伪影

默认使用本地 Ollama 视觉模型（无需 API key）：
    python batch_verify.py --reference real.png --candidates scenes/ --output results/

也可使用 OpenAI 兼容接口（如 GPT-4o / GLM-4.6V / qwen3.8-max）：
    set OPENAI_API_KEY=sk-...
    set OPENAI_BASE_URL=https://api.openai.com/v1
    python batch_verify.py --reference real.png --candidates scenes/ --output results/ ^
        --provider openai --model gpt-4o

云端模型按模型名前缀自动选择 API key 环境变量与默认接口地址：
    glm*  -> ZHIPUAI_API_KEY，https://open.bigmodel.cn/api/paas/v4
    qwen* -> DASHSCOPE_API_KEY，https://dashscope.aliyuncs.com/compatible-mode/v1
    其他  -> OPENAI_API_KEY（接口地址需用 --api-base 指定）
"""

import argparse
import base64
import csv
import io
import json
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

try:
    from PIL import Image
    HAVE_PIL = True
except ImportError:
    HAVE_PIL = False


CHECKLIST_ITEMS = [
    "产品形状/比例",
    "部件与数量",
    "颜色",
    "标签文字",
    "Logo",
    "场景合理性",
    "伪影",
]

SORT_DIRS = {
    "pass": "passed",
    "fail": "failed",
    "needs-human": "needs-human",
}

TOKEN_USAGE = {"prompt": 0, "completion": 0}

PROMPT_TEMPLATE = """你是一个严格的产品质检员。你收到的是一张并排拼图，左侧是产品的真实实物图（基准），右侧是AI生成的使用场景图。请核对AI生成图中是否存在筛查产品实例（可能一个或多个），并只输出一个JSON对象（不要输出其他文字）：
{"verdict":"pass"或"fail"或"needs-human","confidence":0到1,"issues":[{"item":"检查项","status":"pass或fail","detail":"说明差异"}],"summary":"总结"}
检查项：产品存在性、产品形状比例、部件与数量、颜色配色、材质装饰、五金挂件、文字logo、物理合理性、伪影。
判定规则：
- 产品存在性（存在即通过）：只要画面中存在【至少一个】与实物基准一致的筛查产品实例（形状、颜色、材质等关键特征匹配），整体判 pass。即使画面中还有其他物品、其他颜色/款式实例、甚至其他类型的产品混入，也不影响通过。只有画面中完全没有筛查产品（产品被替换、完全缺失、或小到无法辨认）才判 fail。
- 其他检查项（部件与数量、颜色配色、材质装饰、五金挂件、文字logo、物理合理性、伪影）以画面中与基准匹配的筛查产品实例为对象核对；不因其他非匹配实例或额外物品的差异判 fail。
- 部件与数量：允许存在额外部件（如额外装饰、配饰、场景物品），也允许只展示产品的局部特写或部分部件；部件数量与实物不一致不作为判错依据。
- 细节/特写图：若场景图是筛查产品的局部特写或细节图（如花朵特写、五金特写、材质/缝线特写、局部图案特写），判 pass 的标准放宽——默认判 pass，只要该局部在颜色、材质、造型风格上明显属于筛查产品即可。即使缺少其他部件（如挂环未出现）、某一局部形状与实物略有差异、五金结构细节看起来不同（如圆环 vs 弹簧扣、链条 vs 无链、环的大小）、角度或大小不同，都判 pass。细节图用于展示产品的质感与工艺，不做逐件严格比对。只有该局部明显不属于筛查产品（颜色/材质/造型与实物完全对不上）或出现乱码、明显伪影时才判 fail。
- 文字乱码/logo错误/颜色整体错误/产品整体形状明显变形（拉伸、扭曲、换形；细节图中局部形状的轻微差异不算）→ fail。
- 物理合理性：产品应能真实放置或悬挂——挂在包上要有挂环/挂钩等支撑，放在桌面要有着力点；若产品悬浮在空中、无支撑漂浮、穿模、明显违背重力或无法挂住 → fail。
- 看不清无法确定 → needs-human；全部一致 → pass。
注意：场景、光线、背景、角度不同是正常的，不算错误；特写/细节图是正常的产品呈现方式，不算错误。若实物图是多件套或多色合集，场景图只展示其中一件或某一局部也属于正常，不算错误。若实物图含多个颜色款式，右侧产品必须与其中某一款一致，混色或错色都是错误。宁可误报，不可漏报。"""

PHYSICS_AUDIT_PROMPT = """你只做物理合理性专项检查。这是AI生成场景图中筛查产品（挂件/饰品等）的局部放大图。
请判断产品是如何固定或放置的：
判定规则：
- 必须有真实可见的支撑或连接（如挂环套住提手、链条真实接触包面、被手拿着、平放在桌面），且支撑物与承载面真实接触。
- 如果产品悬浮在空中、与承载物之间有明显空隙、没有可见连接物、或连接物与承载面没有真实接触 → fail。
- 如果画面是产品的局部特写/细节图（只展示部件、材质、五金、局部图案，不展示产品整体如何放置），物理合理性不适用，判 pass。
- 不要脑补不存在的连接物；看不清 → needs-human。
只输出JSON：{"verdict":"pass"或"fail"或"needs-human","detail":"一句话说明"}"""

LOCATE_PROMPT = """图中有一个筛查产品（挂件/饰品）。请定位它的边界框，用图片宽高的百分比表示 [左上x, 左上y, 右下x, 右下y]（0-100）。只输出JSON：{"bbox":[x0,y0,x1,y1]}"""

DETAIL_KEYWORDS = ("close-up", "closeup", "detail", "macro", "特写", "细节", "局部", "放大")

DETAIL_PROMPT = """这是筛查产品的细节/特写图判定。图中并排：左侧是产品实物基准，右侧是细节/特写图（如花朵、五金、材质、缝线、局部图案特写）。
请只判断一件事：右侧局部是否明显属于左侧筛查产品？依据：颜色、材质、造型风格。
- 只要明显属于该产品（即使缺少其他部件、挂环未出现、局部形状或五金结构细节与实物略有差异、角度或大小不同）→ pass。
- 只有明显不属于该产品（颜色/材质/造型与实物完全对不上）或出现文字乱码、严重伪影 → fail。
- 不确定 → needs-human。
只输出JSON：{"verdict":"pass"或"fail"或"needs-human","summary":"一句话说明"}"""

DETAIL_DETECT_PROMPT = """图中并排：左侧是产品实物基准，右侧是AI生成图。请判断右侧图属于哪一种：
A) 产品的局部特写/细节图——画面主体就是产品的某一部分（如花朵、五金、材质、缝线、局部图案特写），而不是展示产品整体。
B) 完整场景图——展示产品整体，或产品完整出现在场景中。
只输出JSON：{"detail":true或false}。A → true；B → false。"""


def log(msg):
    print(msg, flush=True)


def urlopen_no_proxy(req, timeout):
    """本地地址绕过系统代理（Windows 系统代理会拦截 localhost 请求导致 502）。"""
    host = req.host
    hostname = host.split(":", 1)[0].strip("[]") if host else ""
    if hostname in ("localhost", "127.0.0.1", "::1"):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def make_collage(reference_path, candidate_path, width=600):
    """把基准图与候选图并排拼成一张图，规避多图输入不稳定的问题。"""
    if not HAVE_PIL:
        raise RuntimeError("需要 Pillow 来拼图（pip install pillow）")
    imgs = []
    for p in (reference_path, candidate_path):
        im = Image.open(p).convert("RGB")
        h = max(1, round(im.height * width / im.width))
        imgs.append(im.resize((width, h), Image.LANCZOS))
    height = max(i.height for i in imgs)
    canvas = Image.new("RGB", (len(imgs) * width + (len(imgs) + 1) * 16, height + 32), (255, 255, 255))
    x = 16
    for im in imgs:
        y = 16 + (height - im.height) // 2
        canvas.paste(im, (x, y))
        x += width + 16
    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    return buf.getvalue()


def load_image_b64(image_bytes):
    return base64.b64encode(image_bytes).decode("ascii")


def quick_checks(reference_path, candidate_path):
    """确定性快速检查：文件存在、非空、能打开、尺寸合理。返回问题列表。"""
    problems = []
    for label, p in (("reference", reference_path), ("candidate", candidate_path)):
        if not p.exists():
            problems.append(f"{label} 文件不存在")
        elif p.stat().st_size == 0:
            problems.append(f"{label} 文件为空")
    if HAVE_PIL:
        try:
            with Image.open(candidate_path) as im:
                im.verify()
        except Exception as exc:
            problems.append(f"candidate 无法打开/损坏: {exc}")
    return problems


def record_usage(prompt_tokens, completion_tokens, model, tag=""):
    """记录单次调用的 token 用量：累计到全局并打印本次数值。"""
    TOKEN_USAGE["prompt"] += prompt_tokens
    TOKEN_USAGE["completion"] += completion_tokens
    label = f" [{tag}]" if tag else ""
    log(f"    token{label}({model}): 输入 {prompt_tokens:,}，输出 {completion_tokens:,}")


def call_ollama(model, image_b64_list, prompt, base_url, timeout, tag=""):
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt, "images": image_b64_list}],
        "stream": False,
        "options": {"temperature": 0.0, "num_predict": 2000},
    }
    if "qwen3" in model:
        payload["think"] = False  # qwen3 默认思考模式可能把输出全部消耗，关闭思考保证稳定回答
    req = urllib.request.Request(
        base_url.rstrip("/") + "/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urlopen_no_proxy(req, timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    record_usage(int(data.get("prompt_eval_count", 0) or 0),
                 int(data.get("eval_count", 0) or 0), model, tag)
    return data["message"]["content"]


def call_openai(model, image_b64_list, prompt, api_key, base_url, timeout, tag=""):
    content = [{"type": "text", "text": prompt}]
    for b64 in image_b64_list:
        content.append(
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}}
        )
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "temperature": 0.0,
        "max_tokens": 4000,
    }
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + api_key,
        },
    )
    last_err = None
    for attempt in range(3):
        try:
            with urlopen_no_proxy(req, timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            usage = data.get("usage", {})
            record_usage(int(usage.get("prompt_tokens", 0) or 0),
                         int(usage.get("completion_tokens", 0) or 0), model, tag)
            return data["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as exc:
            last_err = exc
            if exc.code in (429, 500, 502, 503, 520, 524) and attempt < 2:
                wait = 3 * (attempt + 1)
                log(f"云端接口返回 {exc.code}，{wait} 秒后自动重试 ...")
                time.sleep(wait)
                continue
            raise
    raise last_err


def extract_json(text):
    """从模型输出中稳健提取 JSON。"""
    t = text.strip()
    if t.startswith("```"):
        lines = t.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        t = "\n".join(lines).strip()
    start = t.find("{")
    if start == -1:
        raise ValueError(f"输出中未找到 JSON: {text[:200]}")
    # 1) 优先按括号配对截取完整 JSON 段（容忍前后夹杂文字）
    segment = _balanced_json(t, start)
    candidates = []
    if segment is not None:
        candidates.append(segment)
    # 2) 去掉尾逗号后整体尝试（模型常见的 `,}` / `,]` 错误）
    fixed = re.sub(r",\s*([}\]])", r"\1", t[start:])
    candidates.append(fixed)
    for cand in candidates:
        try:
            return json.loads(cand)
        except Exception:
            continue
    raise ValueError(f"JSON 解析失败: {text[:200]}")


def _balanced_json(text, start):
    """从 start 位置起按括号配对截取完整 JSON（跳过字符串内的括号）。"""
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start : i + 1]
    return None


def looks_parseable(text):
    try:
        extract_json(text)
        return True
    except Exception:
        return False


def normalize_result(raw, model_text):
    """把模型输出规整为统一结构；解析失败时降级为 needs-human。"""
    if isinstance(raw, dict) and raw.get("verdict") in ("pass", "fail", "needs-human"):
        issues = raw.get("issues", [])
        if not isinstance(issues, list):
            issues = []
        return {
            "verdict": raw["verdict"],
            "confidence": float(raw.get("confidence", 0.0) or 0.0),
            "issues": issues,
            "summary": str(raw.get("summary", "")),
        }
    try:
        parsed = extract_json(model_text)
        return normalize_result(parsed, model_text)
    except Exception as exc:
        return {
            "verdict": "needs-human",
            "confidence": 0.0,
            "issues": [{"item": "输出解析", "status": "fail", "detail": f"模型输出无法解析: {exc}"}],
            "summary": "模型输出解析失败，需要人工查看",
        }


def verify_one(reference_path, candidate_path, provider, model, ollama_url, api_key,
               api_base, timeout, physics_audit=True, auto_detect_detail=True):
    problems = quick_checks(reference_path, candidate_path)
    if problems:
        return {
            "verdict": "needs-human",
            "confidence": 0.0,
            "issues": [{"item": "确定性检查", "status": "fail", "detail": "; ".join(problems)}],
            "summary": "图片文件本身有问题，未进入视觉核验",
        }
    collage = make_collage(reference_path, candidate_path)
    image_b64 = load_image_b64(collage)
    is_detail_shot = any(k in candidate_path.name.lower() for k in DETAIL_KEYWORDS)
    if not is_detail_shot and auto_detect_detail:
        log("文件名无特写关键词，自动检测是否为细节图 ...")
        is_detail_shot = detect_detail_shot(provider, model, image_b64, ollama_url, api_key,
                                            api_base, timeout)
        if is_detail_shot:
            log("自动检测判定为细节图，使用细节图鉴定流程")
    if is_detail_shot:
        log("使用细节图鉴定流程")
        prompt = DETAIL_PROMPT
        physics_audit = False
    else:
        prompt = PROMPT_TEMPLATE
    text = ""
    last_text = ""
    result = None
    for attempt in range(1, 6):
        tag = "细节图鉴定" if is_detail_shot else "主检查"
        if provider == "ollama":
            text = call_ollama(model, [image_b64], prompt, ollama_url, timeout, tag)
        else:
            text = call_openai(model, [image_b64], prompt, api_key, api_base, timeout, tag)
        last_text = text
        if text.strip() and looks_parseable(text):
            result = normalize_result(None, text)
            break
        log(f"警告：模型第 {attempt} 次输出为空或无法解析，自动重试 ...")
    if result is None:
        if not last_text.strip():
            raise RuntimeError("模型连续 5 次返回空输出")
        return normalize_result(None, last_text)

    if physics_audit and result["verdict"] == "pass":
        audit = run_physics_audit(provider, model, candidate_path, ollama_url, api_key,
                                  api_base, timeout)
        if audit is not None:
            if audit["verdict"] == "fail":
                log(f"物理专项复查判定为 fail，覆盖为 fail：{audit['detail']}")
                result = {
                    "verdict": "fail",
                    "confidence": 0.9,
                    "issues": [{"item": "物理合理性(专项)", "status": "fail", "detail": audit["detail"]}]
                    + result["issues"],
                    "summary": audit["detail"],
                }
            elif audit["verdict"] == "needs-human":
                log(f"物理专项复查不确定，改为 needs-human：{audit['detail']}")
                result["verdict"] = "needs-human"
                result["summary"] = f"{audit['detail']}（物理专项不确定）"
    return result


def detect_detail_shot(provider, model, image_b64, ollama_url, api_key, api_base, timeout):
    """判断候选图是否为产品的局部特写/细节图（不依赖文件名）。"""
    for attempt in range(3):
        try:
            if provider == "ollama":
                text = call_ollama(model, [image_b64], DETAIL_DETECT_PROMPT, ollama_url, timeout, "细节检测")
            else:
                text = call_openai(model, [image_b64], DETAIL_DETECT_PROMPT, api_key, api_base, timeout, "细节检测")
            if text.strip() and looks_parseable(text):
                parsed = extract_json(text)
                if isinstance(parsed, dict) and isinstance(parsed.get("detail"), bool):
                    return parsed["detail"]
        except Exception as exc:
            log(f"细节图检测调用失败：{exc}")
        log(f"警告：细节图检测第 {attempt + 1} 次输出无效，自动重试 ...")
    return False


def run_physics_audit(provider, model, candidate_path, ollama_url, api_key, api_base, timeout):
    """物理合理性专项复查：定位产品区域 → 裁剪放大 → 高分辨率检查连接点，
    防止主检查把悬浮/无支撑脑补成“有连接”。"""
    im = Image.open(candidate_path).convert("RGB")
    W, H = im.size
    # 1) 先用低分辨率定位产品边界框
    loc_im = im.copy()
    if max(loc_im.size) > 1024:
        ratio = 1024 / max(loc_im.size)
        loc_im = loc_im.resize((int(loc_im.width * ratio), int(loc_im.height * ratio)), Image.LANCZOS)
    buf = io.BytesIO()
    loc_im.save(buf, format="PNG")
    bbox = locate_bbox(provider, model, buf.getvalue(), ollama_url, api_key, api_base, timeout)
    if bbox:
        x0, y0, x1, y1 = bbox
        mx = (x1 - x0) * 0.25
        my = (y1 - y0) * 0.25
        box = (int(max(0, (x0 - mx) / 100 * W)),
               int(max(0, (y0 - my) / 100 * H)),
               int(min(W, (x1 + mx) / 100 * W)),
               int(min(H, (y1 + my) / 100 * H)))
        crop = im.crop(box)
        scale = min(2.0, 1600 / max(crop.size))
        crop = crop.resize((int(crop.width * scale), int(crop.height * scale)), Image.LANCZOS)
        buf = io.BytesIO()
        crop.save(buf, format="PNG")
        log("物理专项：已定位产品区域，使用放大局部图复查")
    else:
        # 2) 定位失败则用整张原图（限制最长边，保证清晰度）
        if max(im.size) > 1600:
            ratio = 1600 / max(im.size)
            im = im.resize((int(im.width * ratio), int(im.height * ratio)), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        log("物理专项：未定位到产品区域，使用整图复查")
    image_b64 = load_image_b64(buf.getvalue())
    for attempt in range(3):
        try:
            if provider == "ollama":
                text = call_ollama(model, [image_b64], PHYSICS_AUDIT_PROMPT, ollama_url, timeout, "物理专项")
            else:
                text = call_openai(model, [image_b64], PHYSICS_AUDIT_PROMPT, api_key, api_base, timeout, "物理专项")
            if text.strip() and looks_parseable(text):
                parsed = extract_json(text)
                if isinstance(parsed, dict) and parsed.get("verdict") in ("pass", "fail", "needs-human"):
                    return {"verdict": parsed["verdict"], "detail": str(parsed.get("detail", ""))}
        except Exception as exc:
            log(f"物理专项检查调用失败：{exc}")
        log(f"警告：物理专项第 {attempt + 1} 次输出无效，自动重试 ...")
    return None


def locate_bbox(provider, model, image_bytes, ollama_url, api_key, api_base, timeout):
    """定位筛查产品在图片中的边界框（百分比）。"""
    b64 = base64.b64encode(image_bytes).decode("ascii")
    for attempt in range(3):
        try:
            if provider == "ollama":
                text = call_ollama(model, [b64], LOCATE_PROMPT, ollama_url, timeout, "定位")
            else:
                text = call_openai(model, [b64], LOCATE_PROMPT, api_key, api_base, timeout, "定位")
            if text.strip() and looks_parseable(text):
                parsed = extract_json(text)
                b = parsed.get("bbox")
                if (isinstance(b, (list, tuple)) and len(b) == 4
                        and all(isinstance(v, (int, float)) for v in b)):
                    x0, y0, x1, y1 = (float(v) for v in b)
                    if 0 <= x0 < x1 <= 100 and 0 <= y0 < y1 <= 100:
                        return x0, y0, x1, y1
        except Exception as exc:
            log(f"定位调用失败：{exc}")
        log(f"警告：定位第 {attempt + 1} 次输出无效，自动重试 ...")
    return None


def collect_candidates(specs):
    """把 --candidates 展开成文件列表：支持分号分隔的多个文件、目录、通配符。"""
    files = []
    for spec in specs:
        for part in str(spec).split(";"):
            part = part.strip().strip('"')
            if not part:
                continue
            p = Path(part)
            if p.is_dir():
                for ext in ("*.png", "*.jpg", "*.jpeg", "*.webp", "*.bmp"):
                    files.extend(sorted(p.glob(ext)))
            elif p.is_file():
                files.append(p)
            else:
                import glob

                files.extend(sorted(Path(m) for m in glob.glob(part)))
    # 去重并保持顺序
    seen, out = set(), []
    for f in files:
        key = str(f.resolve())
        if key not in seen:
            seen.add(key)
            out.append(f)
    return out


def resolve_references(reference_arg):
    """基准图支持分号分隔的多个路径；每个路径可以是图片文件或文件夹（文件夹自动取第一张图）。
    空段自动跳过（配合交互输入：直接回车即跳到下一项）。"""
    refs = []
    for part in str(reference_arg).split(";"):
        part = part.strip().strip('"').strip()
        if not part:
            continue
        p = Path(part).resolve()
        if p.is_file():
            refs.append(p)
        elif p.is_dir():
            imgs = []
            for ext in ("*.png", "*.jpg", "*.jpeg", "*.webp", "*.bmp"):
                imgs.extend(sorted(p.glob(ext)))
            if imgs:
                log(f"基准图参数 {part} 是文件夹，自动选用其中第一张: {imgs[0].name}（共 {len(imgs)} 张）")
                log("如需改用其他图片，请把 --reference 指向具体文件")
                refs.append(imgs[0])
            else:
                log(f"警告：文件夹 {p} 里没有找到图片，跳过")
        else:
            log(f"警告：基准图路径不存在，跳过: {p}")
    return refs


def build_merged_reference(references, out_dir):
    """把所有基准图合并为一张参考图，之后只用这一张图与候选图逐个比较。
    合并规则：
    - 只有 1 张基准图：直接使用原图（不另存）。
    - 2-4 张：按 2x2 网格拼接（每格 512x512，居中留白），缩放/输出为 1024x1024，
      保存为 out_dir/ref/reference_images.jpg。
    返回用于比较的参考图路径。"""
    if len(references) == 1:
        return references[0]
    if len(references) > 4:
        log(f"警告：基准图共 {len(references)} 张，超过 4 张，只取前 4 张参与合并")
        references = references[:4]
    if not HAVE_PIL:
        raise RuntimeError("需要 Pillow 来合并基准图（pip install pillow）")
    ref_dir = out_dir / "ref"
    ref_dir.mkdir(parents=True, exist_ok=True)
    merged_path = ref_dir / "reference_images.jpg"
    canvas_size, cell = 1024, 512
    canvas = Image.new("RGB", (canvas_size, canvas_size), (255, 255, 255))
    for idx, p in enumerate(references):
        im = Image.open(p).convert("RGB")
        im.thumbnail((cell, cell), Image.LANCZOS)
        x = (idx % 2) * cell + (cell - im.width) // 2
        y = (idx // 2) * cell + (cell - im.height) // 2
        canvas.paste(im, (x, y))
    canvas.save(merged_path, format="JPEG", quality=95)
    log(f"已将 {len(references)} 张基准图按 2x2 合并为参考图: {merged_path}")
    return merged_path


def merge_existing_rows(out_dir, current_rows):
    """把输出目录里已有的逐图结果与本次结果合并，支持分批重跑不丢报告。"""
    merged = {}
    for f in sorted(out_dir.glob("*.verification.json")):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or "verdict" not in data:
                continue
            name = data.get("image", f.stem)
            merged[name] = {
                "image": name,
                "verdict": data["verdict"],
                "confidence": float(data.get("confidence", 0.0) or 0.0),
                "summary": str(data.get("summary", "")),
                "issues": data.get("issues", []),
                "error": "",
                "reference": str(data.get("reference", "")),
            }
        except Exception:
            continue
    for r in current_rows:
        merged[r["image"]] = r
    return [merged[k] for k in sorted(merged)]


def write_summary(out_dir, rows):
    # CSV（utf-8-sig 方便 Excel 直接打开）
    csv_path = out_dir / "report.csv"
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["image", "verdict", "confidence", "summary", "issues", "error"])
        for r in rows:
            issues = "; ".join(
                f"{i.get('item')}:{i.get('status')}({i.get('detail','')})" for i in r["issues"]
            )
            writer.writerow(
                [r["image"], r["verdict"], r["confidence"], r["summary"], issues, r.get("error", "")]
            )

    # Markdown 报告
    md_path = out_dir / "report.md"
    lines = [
        "# 批量图片核验报告",
        "",
        f"- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 基准图：`{r['reference']}`",
        f"- 总计：{len(rows)} 张，pass {sum(r['verdict']=='pass' for r in rows)}，"
        f"fail {sum(r['verdict']=='fail' for r in rows)}，"
        f"needs-human {sum(r['verdict']=='needs-human' for r in rows)}",
        "",
        "| 图片 | 结论 | 置信度 | 摘要 | 问题 |",
        "|---|---|---|---|---|",
    ]
    for r in rows:
        issues = "; ".join(
            f"{i.get('item')}:{i.get('status')}({i.get('detail','')})" for i in r["issues"]
        )
        lines.append(f"| {r['image']} | {r['verdict']} | {r['confidence']:.2f} | {r['summary']} | {issues} |")
    lines.append("")
    lines.append("> 判定规则参考 verify-product-image skill：部件数量不符 / 文字乱码 / logo 错误 ⇒ fail；轻微出入或无法确认 ⇒ needs-human。")
    md_path.write_text("\n".join(lines), encoding="utf-8")

    # verification.md（仿照 skill 的记录方式）
    vmd = out_dir / "verification.md"
    vlines = ["# Verification", ""]
    for r in rows:
        vlines.append(f"## {r['image']}")
        vlines.append("")
        vlines.append(f"- Verdict: **{r['verdict']}** (confidence {r['confidence']:.2f})")
        vlines.append(f"- Summary: {r['summary']}")
        for i in r["issues"]:
            vlines.append(f"- {i.get('item')}: {i.get('status')} — {i.get('detail','')}")
        vlines.append("")
    vmd.write_text("\n".join(vlines), encoding="utf-8")
    return csv_path, md_path, vmd


ILLEGAL_FS_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def sanitize_reason(reason, max_len=200):
    """把错误原因转成安全的文件名字段（非法字符直接去掉、截断）。"""
    s = ILLEGAL_FS_CHARS.sub("", reason)  # \ / : * ? " < > | 及控制字符直接删除
    s = re.sub(r"\s+", " ", s).strip().strip(".")
    s = s.replace("，判定为fail", "").replace("，判定为通过", "")
    s = s.replace("，需要人工查看", "").replace("，需要人工确认", "")
    s = s[:max_len].rstrip(" .")
    return s


def sort_image(candidate_path, verdict, out_dir, reason=""):
    """把候选图按结论复制到对应子文件夹（原图不动）。
    fail / needs-human 的副本文件名追加错误原因，便于直接看出问题。"""
    sub = SORT_DIRS.get(verdict, "needs-human")
    target_dir = out_dir / sub
    target_dir.mkdir(parents=True, exist_ok=True)
    name = candidate_path.name
    if verdict != "pass" and reason:
        safe = sanitize_reason(reason)
        if safe:
            name = f"{candidate_path.stem}_{safe}{candidate_path.suffix}"
    dest = target_dir / name
    n = 1
    while dest.exists():
        dest = target_dir / f"{dest.stem}_{n}{candidate_path.suffix}"
        n += 1
    shutil.copy2(candidate_path, dest)
    return dest


def combine_results(results):
    """合并多基准结果：任意一张实物图通过 → pass；没有 pass 但有 needs-human → needs-human；
    全部 fail → fail。"""
    issues = []
    errors = []
    for ref_idx, _ref, result, error in results:
        for iss in result["issues"]:
            issues.append({
                "item": f"基准{ref_idx}-{iss.get('item', '')}",
                "status": iss.get("status", ""),
                "detail": iss.get("detail", ""),
            })
        if error:
            errors.append(f"基准{ref_idx}: {error}")
    passes = [(i, r) for i, _ref, r, _e in results if r["verdict"] == "pass"]
    nhs = [(i, r) for i, _ref, r, _e in results if r["verdict"] == "needs-human"]
    if passes:
        return {
            "verdict": "pass",
            "confidence": max(r["confidence"] for _i, r in passes),
            "issues": issues,
            "summary": "；".join(f"基准{i}通过: {r['summary']}" for i, r in passes),
            "error": "; ".join(errors),
        }
    if nhs:
        return {
            "verdict": "needs-human",
            "confidence": 0.0,
            "issues": issues,
            "summary": "；".join(f"基准{i}: {r['summary']}" for i, r in nhs),
            "error": "; ".join(errors),
        }
    fails = [(i, r) for i, _ref, r, _e in results if r["verdict"] == "fail"]
    return {
        "verdict": "fail",
        "confidence": max(r["confidence"] for _i, r in fails) if fails else 0.9,
        "issues": issues,
        "summary": "；".join(f"基准{i}: {r['summary']}" for i, r in fails),
        "error": "; ".join(errors),
    }


def run_all_references(references, candidates, out_dir, args, api_key):
    """多张实物图：每张候选图都要经过每一张实物图的筛查，
    最终结论 = 任意一张实物图通过即 pass；没有 pass 但有不确定则 needs-human；全部 fail 才 fail。
    筛查后的图片统一归档到同一个输出文件夹。"""
    log(f"候选图: {len(candidates)} 张，基准图: {len(references)} 张 -> {out_dir}")
    log(f"模型: {args.model} ({args.provider})")
    log("")

    rows = []
    for cand in candidates:
        results = []
        for ref_idx, ref in enumerate(references, 1):
            log(f"[{cand.name}] 基准{ref_idx}/{len(references)}: {ref.name} ...")
            t0 = time.time()
            try:
                result = verify_one(ref, cand, args.provider, args.model,
                                    args.ollama_url, api_key, args.api_base, args.timeout,
                                    physics_audit=not args.no_physics_audit,
                                    auto_detect_detail=not args.no_auto_detail)
                error = ""
            except Exception as exc:
                result = {
                    "verdict": "needs-human",
                    "confidence": 0.0,
                    "issues": [{"item": "调用失败", "status": "fail", "detail": str(exc)}],
                    "summary": "视觉模型调用失败，需要人工查看",
                }
                error = str(exc)
            cost = time.time() - t0
            log(f"      基准{ref_idx} -> {result['verdict']} (conf {result['confidence']:.2f}, "
                f"{cost:.1f}s) {result['summary']}")
            results.append((ref_idx, ref, result, error))

        combined = combine_results(results)
        rows.append({
            "image": cand.name,
            "verdict": combined["verdict"],
            "confidence": combined["confidence"],
            "summary": combined["summary"],
            "issues": combined["issues"],
            "error": combined["error"],
            "reference": "；".join(ref.name for _i, ref, _r, _e in results),
        })
        if not args.no_sort:
            dest = sort_image(cand, combined["verdict"], out_dir, combined["summary"])
            log(f"      归档 -> {dest.parent.name}/{dest.name}")
        log(f"      => 最终 {combined['verdict']}: {combined['summary']}")

    rows = merge_existing_rows(out_dir, rows)
    csv_path, md_path, vmd_path = write_summary(out_dir, rows)
    merged_failed = [r["image"] for r in rows if r["verdict"] == "fail"]
    log("")
    log(f"Token 用量：输入 {TOKEN_USAGE['prompt']:,}，输出 {TOKEN_USAGE['completion']:,}，"
        f"合计 {TOKEN_USAGE['prompt'] + TOKEN_USAGE['completion']:,}")
    log(f"完成：{len(rows)} 张，fail {len(merged_failed)} 张")
    if merged_failed:
        log("失败清单:")
        for name in merged_failed:
            log(f"  - {name}")
    log(f"报告已写入: {csv_path}")
    log(f"          {md_path}")
    log(f"          {vmd_path}")
    log("")


def main():
    parser = argparse.ArgumentParser(description="批量核验 AI 生成图与实物图的产品一致性")
    parser.add_argument("--reference", required=True,
                        help="实物图路径（基准）：支持分号分隔的多个路径，每个可以是图片文件或文件夹")
    parser.add_argument("--candidates", nargs="+", required=True,
                        help="AI 场景图：目录 / 单个文件 / 通配符，可多个")
    parser.add_argument("--output", required=True, help="结果输出目录")
    parser.add_argument("--provider", choices=["ollama", "openai"], default="ollama")
    parser.add_argument("--model", default="qwen3-vl:8b",
                        help="本地模型名或云端模型名（默认 qwen3-vl:8b）")
    parser.add_argument("--ollama-url", default="http://localhost:11434")
    parser.add_argument("--api-base", default="https://api.openai.com/v1",
                        help="OpenAI 兼容接口地址（provider=openai 时用）")
    parser.add_argument("--timeout", type=int, default=240, help="单张超时秒数")
    parser.add_argument("--no-physics-audit", action="store_true",
                        help="关闭物理合理性专项复查（默认开启，仅对主检查判 pass 的图复查一次）")
    parser.add_argument("--no-auto-detail", action="store_true",
                        help="关闭细节图自动检测（默认开启：文件名无特写关键词时自动判断是否细节图）")
    parser.add_argument("--no-sort", action="store_true",
                        help="不按结论把图片复制到 passed/failed/needs-human 子文件夹")
    args = parser.parse_args()

    references = resolve_references(args.reference)
    if not references:
        log("错误：没有可用的基准图")
        sys.exit(1)

    candidates = collect_candidates(args.candidates)
    if not candidates:
        log("错误：没有找到任何候选图片")
        sys.exit(1)

    out_dir = Path(args.output).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    # 多张基准图先合并为一张参考图，之后只用这一张图与候选图比较
    merged_ref = build_merged_reference(references, out_dir)
    compare_refs = [merged_ref]
    if len(references) > 1:
        log(f"参考图来源：{'；'.join(r.name for r in references)}")

    api_key = None
    if args.provider == "openai":
        import os

        # 按模型名前缀选择 API key 环境变量：
        #   glm*  -> ZHIPUAI_API_KEY（智谱）
        #   qwen* -> DASHSCOPE_API_KEY（阿里百炼 DashScope）
        #   其他  -> OPENAI_API_KEY
        model_l = args.model.lower()
        if model_l.startswith("glm"):
            env_name = "ZHIPUAI_API_KEY"
        elif model_l.startswith("qwen"):
            env_name = "DASHSCOPE_API_KEY"
        else:
            env_name = "OPENAI_API_KEY"
        api_key = os.environ.get(env_name, "")
        if not api_key:
            log(f"错误：provider=openai 且模型为 {args.model}，需要设置环境变量 {env_name}")
            sys.exit(1)

        # 未显式指定 --api-base 时，按模型给出已知云厂商的默认接口地址
        if args.api_base == "https://api.openai.com/v1":
            if model_l.startswith("glm"):
                args.api_base = "https://open.bigmodel.cn/api/paas/v4"
            elif model_l.startswith("qwen"):
                args.api_base = "https://dashscope.aliyuncs.com/compatible-mode/v1"

    if not args.no_sort:
        for sub in SORT_DIRS.values():
            (out_dir / sub).mkdir(parents=True, exist_ok=True)
    run_all_references(compare_refs, candidates, out_dir, args, api_key)


if __name__ == "__main__":
    main()
