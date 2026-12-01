"""环境自检与一键配置：把「跑起一键构建需要什么」集中探测并按需统一补齐。

三处用它：
  1. 插件加载时打日志（缺什么当场 WARNING，不要等用户跑到第 111 秒才炸）
  2. 设置页的 `env_status` / `setup_persona_env` action（参考 nanami_cover 风格的一键配置面板）
  3. 一键构建的 preflight（缺件就拒绝启动，并说清怎么补）

原则：探测只读不下载；一键配置由用户显式触发，默认统一走 ModelScope 国内通道。
"""

from __future__ import annotations

import logging
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import ffmpeg_setup

logger = logging.getLogger(__name__)

_FFMPEG_APPROX_BYTES = 40 * 1024 * 1024
_RUNTIME_APPROX_BYTES = 250 * 1024 * 1024
_NODE_VER_CACHE: dict[str, str] = {}


def _no_window_kwargs() -> dict[str, Any]:
    if os.name != "nt":
        return {}
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}


# ── 单项探测 ────────────────────────────────────────────────────────────
def _resolve_node() -> str:
    """按 mind_bridge 的口径找 node：环境变量 → 常见安装位置 → PATH。"""
    for raw in (
        os.environ.get("SHINSEKAI_NANAMI_NODE", ""),
        os.environ.get("NANAMI_NODE", ""),
        str(Path.home() / ".local" / "bin" / "node"),
        str(Path.home() / ".local" / "node" / "bin" / "node"),
        "/opt/homebrew/bin/node",
        "/usr/local/bin/node",
        "/usr/bin/node",
    ):
        text = str(raw or "").strip()
        if text and Path(text).is_file():
            return text
    try:
        from .mind_bridge import _COMMON_NODE_PATHS

        for cand in _COMMON_NODE_PATHS:
            if Path(cand).is_file():
                return str(cand)
    except Exception:  # noqa: BLE001
        pass
    return shutil.which("node") or ""


def _node_info() -> dict[str, Any]:
    """node 是可选依赖：缺了只影响心理模型与字面守卫，聊天照常。"""
    found = _resolve_node()
    version = ""
    if found:
        cached = _NODE_VER_CACHE.get(found)
        if cached is not None:
            version = cached
        else:
            try:
                out = subprocess.run(
                    [found, "--version"],
                    capture_output=True, text=True, timeout=8,
                    **_no_window_kwargs(),
                )
                version = (out.stdout or "").strip()
            except Exception:  # noqa: BLE001
                version = ""
            if version:
                _NODE_VER_CACHE[found] = version
    return {
        "id": "node",
        "label": "Node.js 18+（心理模型 / 字面守卫）",
        "required": False,
        "ok": bool(found),
        "detail": f"{version or '未知版本'} · {found}" if found else "未找到 node（可选）",
        "hint": "缺了只会少「此刻」卡片与守卫，其余功能不受影响。需要就装 Node 18+ 或在设置里填 node_exe。",
    }


def _asr_info() -> dict[str, Any]:
    """ASR 分两层：解释器里有没有 faster-whisper、本地模型目录有没有。"""
    try:
        from . import bili_asr

        env = bili_asr._resolve_asr_environment()
    except Exception as exc:  # noqa: BLE001
        return {
            "id": "asr",
            "label": "本地语音识别（B 站音轨转写）",
            "required": True,
            "ok": False,
            "japanese_ok": False,
            "has_whisper_pkg": False,
            "has_whisper_model": False,
            "whisper_model_dir": "",
            "whisper_mode": "",
            "private_version": "",
            "installing": False,
            "has_funasr": False,
            "gpt_python_ok": False,
            "gpt_python_error": "",
            "gsv_configured": "",
            "gsv_root": "",
            "detail": f"探测失败：{type(exc).__name__}: {exc}",
            "hint": "请点击「一键配置 ASR 与建模环境」通过 ModelScope 自动补齐。",
        }

    has_gpt = bool(env.get("gpt_python"))
    gpt_python_ok = bool(env.get("gpt_python_ok", has_gpt))
    gpt_python_error = str(env.get("gpt_python_error") or "")
    whisper_python = str(env.get("whisper_python") or "")
    whisper_mode = str(env.get("whisper_mode") or "")
    whisper_model_dir = str(env.get("whisper_model_dir") or "")
    has_whisper_model = bool(whisper_model_dir)
    has_funasr_models = bool(env.get("funasr_models"))
    has_vosk = bool(env.get("vosk_model_path"))

    private: dict[str, Any] = {}
    try:
        from . import asr_runtime

        private = asr_runtime.status()
    except Exception:  # noqa: BLE001
        private = {}

    backends: list[str] = []
    if whisper_python and has_whisper_model:
        where = "整合包环境" if whisper_mode == "bundle" else "插件私有环境"
        backends.append(f"Faster-Whisper（日文/多语种，{where}）")
    if has_funasr_models and has_gpt and gpt_python_ok:
        backends.append("FunASR（仅中文）")
    if has_vosk:
        backends.append("Vosk")

    japanese_ok = bool(whisper_python and has_whisper_model)
    if backends:
        detail = "、".join(backends)
        if not japanese_ok:
            detail += "｜缺 Faster-Whisper 日文模型"
    elif whisper_python and not has_whisper_model:
        detail = "有 faster-whisper 运行环境，但缺少模型文件"
    elif not has_gpt:
        detail = "未安装私有 ASR 运行环境，也没有可用的 GPT-SoVITS 环境"
    else:
        detail = "整合包解释器不可用或缺少 faster-whisper，且无私有运行环境"

    if japanese_ok:
        hint = ""
    elif not whisper_python and not has_whisper_model:
        hint = "点击「一键配置 ASR 与建模环境」，将通过 ModelScope 统一补齐运行环境与语音模型。"
    elif not has_whisper_model:
        hint = "点击「一键配置 ASR 与建模环境」，将通过 ModelScope 自动下载 Faster-Whisper 模型（约 484 MB）。"
    else:
        hint = "点击「一键配置 ASR 与建模环境」，将自动安装私有 faster-whisper 运行环境（约 250 MB）。"

    install = (private.get("install") or {}) if isinstance(private, dict) else {}
    return {
        "id": "asr",
        "label": "本地语音识别（B 站音轨转写）",
        "required": True,
        "ok": bool(backends),
        "japanese_ok": japanese_ok,
        "has_whisper_pkg": bool(whisper_python),
        "has_whisper_model": has_whisper_model,
        "whisper_model_dir": whisper_model_dir,
        "whisper_mode": whisper_mode,
        "private_version": (private.get("version") or "") if isinstance(private, dict) else "",
        "installing": install.get("status") == "running",
        "install": install,
        "has_funasr": bool(has_funasr_models and has_gpt and gpt_python_ok),
        "has_funasr_models": has_funasr_models,
        "gpt_python_ok": gpt_python_ok,
        "gpt_python_error": gpt_python_error,
        "gsv_configured": str(env.get("gsv_configured") or ""),
        "gsv_root": str(env.get("gsv_root") or ""),
        "detail": detail,
        "hint": hint,
    }


def _ffmpeg_info() -> dict[str, Any]:
    st = ffmpeg_setup.status()
    ok = bool(st.get("available"))
    snap = st.get("install") or {}
    detail = st.get("path") or "未找到 ffmpeg"
    if not ok and snap.get("status") == "running":
        detail = f"正在安装… {snap.get('message') or ''}"
    return {
        "id": "ffmpeg",
        "label": "ffmpeg（音轨转码，必需）",
        "required": True,
        "ok": ok,
        "detail": detail,
        "hint": "" if ok else "点击「一键配置 ASR 与建模环境」，将自动下载静态 ffmpeg 到插件数据目录。",
        "installing": snap.get("status") == "running",
        "install": snap,
        "bin_dir": st.get("bin_dir", ""),
    }


def _platform_info() -> dict[str, Any]:
    return {
        "id": "platform",
        "label": "运行平台",
        "required": False,
        "ok": True,
        "detail": f"{platform.system()} {platform.release()} / {platform.machine()} · Python {sys.version.split()[0]}",
        "hint": "",
    }


def _build_gsv_summary(asr: dict[str, Any]) -> dict[str, Any]:
    """汇总已绑定 GSV 目录的可复用状态与异常诊断（参考 nanami_cover）。"""
    configured = str(asr.get("gsv_configured") or "")
    root = str(asr.get("gsv_root") or "")
    py_ok = bool(asr.get("gpt_python_ok"))
    py_err = str(asr.get("gpt_python_error") or "")
    has_funasr_models = bool(asr.get("has_funasr_models"))
    whisper_in_gsv = bool(
        root and asr.get("whisper_model_dir")
        and Path(str(asr["whisper_model_dir"])).resolve().is_relative_to(Path(root).resolve())
    )

    if not root:
        if configured:
            return {
                "found": False,
                "configured": configured,
                "dir": "",
                "ok": False,
                "level": "warn",
                "summary": f"已绑定 GSV 路径不存在（{configured}），请检查宿主设置",
            }
        return {
            "found": False,
            "configured": "",
            "dir": "",
            "ok": True,
            "level": "ok",
            "summary": "未绑定 GSV（插件私有环境可独立运行）",
        }

    name = Path(root).name or root
    parts: list[str] = []
    if whisper_in_gsv:
        parts.append("含 Faster-Whisper 模型")
    if has_funasr_models:
        parts.append("含 FunASR 中文模型" if py_ok else "含 FunASR 目录（但 GSV Python 启动异常）")
    if not whisper_in_gsv:
        parts.append("无 Faster-Whisper 模型（需通过 ModelScope 补齐）")

    if not py_ok and py_err:
        return {
            "found": True,
            "configured": configured,
            "dir": root,
            "ok": False,
            "level": "warn",
            "summary": f"{name} · Python 启动异常（{py_err}），已改用私有环境",
        }
    return {
        "found": True,
        "configured": configured,
        "dir": root,
        "ok": True,
        "level": "ok" if whisper_in_gsv else "warn",
        "summary": f"已绑定 {name}：" + "，".join(parts),
    }


# ── 汇总与一键配置 ───────────────────────────────────────────────────────
def report(model_id: str = "faster-whisper-small") -> dict[str, Any]:
    plat = _platform_info()
    ff = _ffmpeg_info()
    asr = _asr_info()
    node = _node_info()
    items = [plat, ff, asr, node]
    blocking = [i for i in items if i["required"] and not i["ok"]]

    try:
        from . import asr_downloads

        models_snap = asr_downloads.probe_models()
    except Exception:  # noqa: BLE001
        models_snap = {"models": [], "any_running": False}

    picked_id = str(model_id or "faster-whisper-small").strip()
    model_row = next(
        (m for m in (models_snap.get("models") or []) if m.get("id") == picked_id),
        (models_snap.get("models") or [{}])[0],
    )
    model_approx_bytes = int(model_row.get("approx_mb") or 484) * 1024 * 1024

    ffmpeg_ok = bool(ff["ok"])
    runtime_ok = bool(asr.get("has_whisper_pkg"))
    model_ok = bool(asr.get("has_whisper_model"))
    gsv = _build_gsv_summary(asr)

    missing_labels: list[str] = []
    missing_bytes = 0
    if not ffmpeg_ok:
        missing_labels.append("FFmpeg 音轨转码工具")
        missing_bytes += _FFMPEG_APPROX_BYTES
    if not runtime_ok:
        missing_labels.append("Faster-Whisper 运行环境")
        missing_bytes += _RUNTIME_APPROX_BYTES
    if not model_ok:
        missing_labels.append(f"{picked_id} 语音模型")
        missing_bytes += model_approx_bytes

    dl_running = bool(models_snap.get("any_running"))
    any_running = bool(ff.get("installing") or asr.get("installing") or dl_running)
    overall_ready = bool(ffmpeg_ok and runtime_ok and model_ok)

    # 生成 6 张状态卡片（对齐 nanami_cover 的 .probe-grid 风格）
    if runtime_ok:
        where = "GSV 整合包" if asr.get("whisper_mode") == "bundle" else "插件私有环境"
        ver = f" {asr['private_version']}" if asr.get("private_version") and where == "插件私有环境" else ""
        rt_detail = f"Faster-Whisper{ver}（{where}）"
    elif asr.get("installing"):
        inst = asr.get("install") or {}
        pct = f" {round(float(inst.get('percent') or 0))}%" if inst.get("percent") else ""
        rt_detail = f"正在安装{pct} · {inst.get('message') or ''}".strip(" ·")
    else:
        rt_detail = "未安装（一键配置将自动装至插件目录）"

    if model_ok:
        wdir = Path(str(asr.get("whisper_model_dir") or ""))
        mdl_detail = f"已就绪（{wdir.name}）"
    elif dl_running:
        running_row = next((m for m in (models_snap.get("models") or []) if m.get("status") == "running"), {})
        mdl_detail = running_row.get("message") or "正在通过 ModelScope 下载…"
    elif asr.get("has_funasr"):
        mdl_detail = "仅 GSV 中文 FunASR，缺日文 Whisper 模型"
    else:
        mdl_detail = f"未下载（默认 {picked_id}，约 {round(model_approx_bytes / 1048576)} MB）"

    checks = [
        {
            "id": "ffmpeg",
            "title": "FFmpeg 音轨转码",
            "ok": ffmpeg_ok,
            "level": "ok" if ffmpeg_ok else ("warn" if ff.get("installing") else "bad"),
            "detail": ff["detail"],
        },
        {
            "id": "asr_runtime",
            "title": "ASR 推理引擎",
            "ok": runtime_ok,
            "level": "ok" if runtime_ok else "warn",
            "detail": rt_detail,
        },
        {
            "id": "asr_model",
            "title": "ASR 语音模型（ModelScope）",
            "ok": model_ok,
            "level": "ok" if model_ok else "warn",
            "detail": mdl_detail,
        },
        {
            "id": "gsv",
            "title": "关联 GSV 目录复用",
            "ok": bool(gsv["ok"]),
            "level": gsv["level"],
            "detail": gsv["summary"],
        },
        {
            "id": "node",
            "title": "Node.js（心理模型 / 守卫）",
            "ok": bool(node["ok"]),
            "level": "ok" if node["ok"] else "warn",
            "detail": node["detail"],
        },
        {
            "id": "platform",
            "title": "运行平台",
            "ok": True,
            "level": "ok",
            "detail": plat["detail"],
        },
    ]

    # 汇总当前正在跑的任务进度，给顶部横幅展示实时进度条
    running_messages: list[str] = []
    running_pcts: list[float] = []
    if ff.get("installing"):
        inst = ff.get("install") or {}
        running_messages.append(f"FFmpeg：{inst.get('message') or '安装中…'}")
        running_pcts.append(float(inst.get("percent") or 0.0))
    if asr.get("installing"):
        inst = asr.get("install") or {}
        running_messages.append(f"ASR 运行环境：{inst.get('message') or '安装中…'}")
        running_pcts.append(float(inst.get("percent") or 0.0))
    for m in models_snap.get("models") or []:
        if m.get("status") == "running":
            running_messages.append(f"模型 {m.get('id')}：{m.get('message') or '下载中…'}")
            running_pcts.append(float(m.get("percent") or 0.0))

    return {
        "ok": not blocking,
        "overall_ready": overall_ready,
        "any_running": any_running,
        "missing_count": len(missing_labels),
        "missing_bytes": missing_bytes,
        "missing_labels": missing_labels,
        "running_percent": round(sum(running_pcts) / len(running_pcts), 1) if running_pcts else 0.0,
        "running_message": " ｜ ".join(running_messages),
        "gsv": gsv,
        "checks": checks,
        "items": items,
        "blocking": [i["id"] for i in blocking],
        "summary": "环境就绪" if not blocking else "缺少：" + "、".join(i["label"].split("（")[0] for i in blocking),
    }


def start_setup(model_id: str = "faster-whisper-small", channel: str = "modelscope") -> dict[str, Any]:
    """一键补齐所有缺失项（FFmpeg + Faster-Whisper 运行环境 + ModelScope 语音模型）。"""
    from . import asr_downloads, asr_runtime

    mid = str(model_id or "faster-whisper-small").strip()
    ch = str(channel or "modelscope").strip().lower() or "modelscope"
    current = report(mid)
    if current["overall_ready"]:
        return {
            "kind": "success",
            "started": [],
            "message": "ASR 与建模环境已全部就绪，可直接开始一键构建。",
            "report": current,
            "asr_models": asr_downloads.probe_models(),
        }

    started: list[str] = []
    notes: list[str] = []

    if not ffmpeg_setup.resolve():
        ff_snap = ffmpeg_setup.start_install()
        if ff_snap.get("status") == "running":
            started.append("FFmpeg")

    asr = _asr_info()
    if not asr.get("has_whisper_pkg"):
        rt_snap = asr_runtime.start_install()
        if rt_snap.get("status") == "running":
            started.append("Faster-Whisper 运行环境")

    if not asr.get("has_whisper_model"):
        dl_res = asr_downloads.start_download(mid, channel=ch)
        if dl_res.get("started"):
            started.append(f"{mid}（ModelScope）")
        elif dl_res.get("already_ready"):
            notes.append(dl_res.get("message") or f"{mid} 已就绪")

    if started:
        msg = f"已启动一键配置（{len(started)} 项：{'、'.join(started)}，统一使用 ModelScope 通道）"
        if notes:
            msg += "；" + "；".join(notes)
        kind = "success"
    elif current["any_running"]:
        msg = "一键配置任务正在后台进行中，请观察实时进度。"
        kind = "info"
    else:
        msg = "；".join(notes) if notes else "环境已更新，请重新检查状态。"
        kind = "info"

    return {
        "kind": kind,
        "started": started,
        "message": msg,
        "report": report(mid),
        "asr_models": asr_downloads.probe_models(),
    }


def preflight(*, allow_download: bool = True,
              progress=None) -> tuple[bool, str, list[str]]:
    """一键构建开跑前检查。

    返回 (能否开始, 给用户的一句话, 需要写进任务日志的提示列表)。
    ffmpeg 是硬门槛（没有它连音轨都转不了），ASR 是软门槛（缺了还能靠字幕建角色）。
    """
    notes: list[str] = []
    path, note = ffmpeg_setup.ensure(allow_download=allow_download, progress=progress)
    if not path:
        return False, f"缺少 ffmpeg，无法处理音轨。{note}。请点「一键配置 ASR 与建模环境」后重试。", notes
    if note:
        notes.append(f"ffmpeg：{note}")

    asr = _asr_info()
    if not asr["ok"]:
        notes.append("本地 ASR 不可用：本次只用字幕与百科建语料，6 桶可能填不满。")
    else:
        notes.append(f"ASR：{asr['detail']}")
    return True, "环境检查通过", notes


def log_startup_summary() -> None:
    """插件加载时打一份简报，缺件当场 WARNING。"""
    rep = report()
    for item in rep["items"]:
        if item["required"] and not item["ok"]:
            logger.warning("环境自检：%s 缺失（%s）", item["label"], item.get("hint") or item["detail"])
    if rep["ok"]:
        logger.info("环境自检：%s", rep["summary"])
    else:
        logger.warning("环境自检：%s", rep["summary"])
