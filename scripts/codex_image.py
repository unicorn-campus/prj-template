#!/usr/bin/env python3
"""Codex(ChatGPT 구독 로그인)로 이미지를 만드는 CLI.

API 키를 쓰지 않음. Codex CLI가 ChatGPT 계정으로 로그인되어 있을 때
`codex exec`의 기본 이미지 생성 도구(image_gen)를 불러 그림을 만들고,
`$CODEX_HOME/generated_images/{대화 번호}/`에 저장된 결과를 원하는 위치로 복사함.

사용 예:
    python3 codex_image.py "아침 산길을 걷는 50대 부부, 수채화풍"
    python3 codex_image.py --prompt-file prompt.txt --output-dir ./images --output-name persona
    python3 codex_image.py "같은 인물, 웃는 얼굴로" --ref ./images/persona.png
    python3 codex_image.py "산길 아이콘" --count 3 --aspect square
    python3 codex_image.py --check        # 설치와 구독 로그인 상태만 확인

의존성: Python 3.9 이상(표준 라이브러리만), Codex CLI(ChatGPT 앱 번들 또는 npm @openai/codex)
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

EXIT_OK, EXIT_USAGE, EXIT_SETUP, EXIT_RUN, EXIT_NO_IMAGE, EXIT_TIMEOUT = 0, 2, 3, 4, 5, 6

CODEX_CANDIDATES = [
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
    "/Applications/Codex.app/Contents/Resources/codex",
    str(Path.home() / ".npm-global/bin/codex"),
    "/opt/homebrew/bin/codex",
    "/usr/local/bin/codex",
]
API_KEY_ENVS = ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL")
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
ASPECT_HINTS = {
    "square": "square 1:1 composition",
    "landscape": "wide landscape 16:9 composition",
    "portrait": "tall portrait 3:4 composition",
}


def log(msg: str, quiet: bool = False) -> None:
    if not quiet:
        print(msg, file=sys.stderr, flush=True)


def find_codex(explicit: str | None) -> str | None:
    """codex 실행 파일 경로를 찾음. 우선순위: --codex-bin > CODEX_BIN > PATH > 알려진 설치 위치."""
    for cand in (explicit, os.environ.get("CODEX_BIN")):
        if cand:
            return cand if Path(cand).exists() else None
    found = shutil.which("codex")
    if found:
        return found
    return next((c for c in CODEX_CANDIDATES if Path(c).exists()), None)


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def subscription_env() -> dict:
    """API 키 환경변수를 지운 환경. Codex가 API 과금이 아니라 구독 로그인을 쓰게 함."""
    env = dict(os.environ)
    for k in API_KEY_ENVS:
        env.pop(k, None)
    return env


def check_login(codex: str) -> tuple[bool, str]:
    """`codex login status` 결과로 ChatGPT 구독 로그인인지 판정."""
    try:
        r = subprocess.run([codex, "login", "status"], capture_output=True, text=True,
                           timeout=30, env=subscription_env(), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"로그인 상태 확인 실패: {e}"
    out = (r.stdout + r.stderr).strip()
    return ("chatgpt" in out.lower() and r.returncode == 0), out


def build_prompt(user_prompt: str, count: int, aspect: str | None, has_ref: bool, transparent: bool) -> str:
    """Codex 에이전트에게 줄 지시문. 기본 image_gen 도구만 쓰고 셸과 API 경로는 쓰지 않게 함."""
    lines = [
        "You are being called from a non-interactive image generation CLI.",
        f"Use your built-in image generation tool (image_gen) to create exactly {count} image(s).",
        "Rules:",
        "- Use ONLY the built-in image_gen tool. Do NOT use scripts/image_gen.py, any API key, or any CLI fallback.",
        "- Do NOT run shell commands, do NOT read or write files, do NOT ask questions.",
        "- If you generate more than one image, make each a distinct variation of the same request.",
    ]
    if has_ref:
        lines.append("- The attached image(s) are references. Edit or follow them as the request describes.")
    if aspect:
        lines.append(f"- Composition: {ASPECT_HINTS[aspect]}.")
    if transparent:
        lines.append("- Use a transparent background.")
    lines += [
        "- When finished, reply with only the word DONE. If you cannot generate, reply with FAILED: <reason>.",
        "",
        "Image request:",
        user_prompt.strip(),
    ]
    return "\n".join(lines)


def parse_events(lines) -> dict:
    """`codex exec --json` 출력(JSONL)에서 대화 번호, 에이전트 말, 오류를 뽑음."""
    info = {"thread_id": None, "messages": [], "errors": [], "image_paths": []}
    for raw in lines:
        raw = raw.strip()
        if not raw.startswith("{"):
            continue
        try:
            ev = json.loads(raw)
        except json.JSONDecodeError:
            continue
        t = ev.get("type", "")
        if t == "thread.started":
            info["thread_id"] = ev.get("thread_id")
        elif t in ("error", "turn.failed"):
            err = ev.get("error") if isinstance(ev.get("error"), dict) else ev
            info["errors"].append(str(err.get("message") or err))
        elif t == "item.completed":
            item = ev.get("item") or {}
            if item.get("type") == "agent_message" and item.get("text"):
                info["messages"].append(item["text"])
            if item.get("type") == "error" and item.get("message"):
                info["errors"].append(item["message"])
            for key in ("path", "saved_path", "file_path"):  # 버전에 따라 이미지 항목에 경로가 실릴 수 있음
                p = item.get(key)
                if isinstance(p, str) and Path(p).suffix.lower() in IMAGE_EXTS:
                    info["image_paths"].append(p)
    return info


def collect_images(home: Path, thread_id: str | None, extra: list[str], since: float) -> list[Path]:
    """이번 실행에서 만든 이미지 목록(만든 순서)."""
    found: dict[Path, float] = {}
    if thread_id:
        d = home / "generated_images" / thread_id
        if d.is_dir():
            for p in d.iterdir():
                if p.suffix.lower() in IMAGE_EXTS:
                    found[p] = p.stat().st_mtime
    for p in map(Path, extra):
        if p.exists():
            found[p] = p.stat().st_mtime
    if not found:  # 저장 위치 규칙이 바뀐 경우 대비: 실행 뒤 새로 생긴 파일을 찾음
        root = home / "generated_images"
        if root.is_dir():
            for p in root.rglob("*"):
                if p.suffix.lower() in IMAGE_EXTS and p.stat().st_mtime >= since:
                    found[p] = p.stat().st_mtime
    return [p for p, _ in sorted(found.items(), key=lambda kv: kv[1])]


def target_paths(out_dir: Path, name: str, n: int, ext: str, overwrite: bool) -> list[Path]:
    """저장할 파일 이름. 기존 파일은 덮어쓰지 않고 -v2, -v3 …을 붙임."""
    names = [name] if n == 1 else [f"{name}-{i}" for i in range(1, n + 1)]
    result = []
    for base in names:
        p = out_dir / f"{base}{ext}"
        v = 2
        while p.exists() and not overwrite:
            p = out_dir / f"{base}-v{v}{ext}"
            v += 1
        result.append(p)
    return result


def run(args) -> int:
    quiet = args.quiet
    codex = find_codex(args.codex_bin)
    if not codex:
        log("❌ Codex CLI를 찾지 못했어요. ChatGPT 앱을 설치하거나 `npm i -g @openai/codex` 후 다시 실행해 주세요.\n"
            "   위치를 알면 --codex-bin 또는 CODEX_BIN 환경변수로 지정할 수 있어요.")
        return EXIT_SETUP
    ok, status = check_login(codex)
    if not ok:
        log(f"❌ ChatGPT 구독으로 로그인되어 있지 않아요.\n   상태: {status or '(응답 없음)'}\n"
            f"   해결: 터미널에서 `{codex} login` 실행 후 'Sign in with ChatGPT'를 고르세요.")
        return EXIT_SETUP
    if args.check:
        print(f"✅ 준비됨\n   codex: {codex}\n   로그인: {status}\n   이미지 저장 원본 위치: {codex_home() / 'generated_images'}")
        return EXIT_OK

    if args.prompt_file:
        user_prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    elif args.prompt:
        user_prompt = args.prompt
    elif args.prompt_pos:
        user_prompt = " ".join(args.prompt_pos)
    elif not sys.stdin.isatty():
        user_prompt = sys.stdin.read()
    else:
        log("❌ 그림 설명(프롬프트)을 주세요. 예: codex_image.py \"산길을 걷는 부부\"")
        return EXIT_USAGE
    if not user_prompt.strip():
        log("❌ 그림 설명이 비어 있어요.")
        return EXIT_USAGE

    refs = [str(Path(r).resolve()) for r in (args.ref or [])]
    for r in refs:
        if not Path(r).exists():
            log(f"❌ 참고 이미지가 없어요: {r}")
            return EXIT_USAGE

    prompt = build_prompt(user_prompt, args.count, args.aspect, bool(refs), args.transparent)
    work = Path(tempfile.mkdtemp(prefix="codex-image-"))
    cmd = [codex, "exec", "--json", "--skip-git-repo-check", "-s", "read-only", "-C", str(work)]
    if args.model:
        cmd += ["-m", args.model]
    for r in refs:
        cmd += ["-i", r]
    cmd += ["--", prompt]  # -i가 여러 값을 받으므로 프롬프트와 구분

    log(f"🎨 Codex로 이미지 {args.count}장 생성 중… (보통 30초 ~ 2분)", quiet)
    started = time.time()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=args.timeout,
                              env=subscription_env(), stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        log(f"❌ {args.timeout}초 안에 끝나지 않았어요. --timeout을 늘려 다시 시도해 주세요.")
        return EXIT_TIMEOUT
    finally:
        shutil.rmtree(work, ignore_errors=True)

    info = parse_events(proc.stdout.splitlines())
    if args.verbose:
        log(f"[debug] exit={proc.returncode} thread={info['thread_id']}\n[debug] messages={info['messages']}\n"
            f"[debug] stderr={proc.stderr.strip()[-800:]}")
    images = collect_images(codex_home(), info["thread_id"], info["image_paths"], started - 1)
    if not images:
        reason = "; ".join(info["errors"] + info["messages"][-2:]) or proc.stderr.strip()[-500:] or "원인 미상"
        log(f"❌ 이미지가 만들어지지 않았어요(종료 코드 {proc.returncode}).\n   Codex 응답: {reason}\n"
            "   구독 사용 한도를 넘었거나, 요청이 정책에 걸렸을 수 있어요. --verbose로 자세히 볼 수 있어요.")
        return EXIT_RUN if proc.returncode else EXIT_NO_IMAGE

    out_dir = Path(args.output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    picked = images[: args.count] if not args.keep_all else images
    targets = target_paths(out_dir, args.output_name, len(picked), picked[0].suffix.lower(), args.overwrite)
    saved = []
    for src, dst in zip(picked, targets):
        shutil.copy2(src, dst)
        saved.append(str(dst))
    if len(images) < args.count:
        log(f"⚠️ 요청 {args.count}장 중 {len(images)}장만 만들어졌어요.")

    elapsed = time.time() - started
    if args.json:
        print(json.dumps({"saved": saved, "source": [str(p) for p in picked],
                          "thread_id": info["thread_id"], "seconds": round(elapsed, 1)}, ensure_ascii=False))
    else:
        for s in saved:
            print(s)
        log(f"✅ {len(saved)}장 저장 완료({elapsed:.0f}초)", quiet)
    return EXIT_OK


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        prog="codex_image.py",
        description="ChatGPT 구독으로 로그인한 Codex를 이용해 이미지를 만듦(API 키 사용 안 함)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "예:\n"
            "  codex_image.py \"아침 산길을 걷는 50대 부부, 수채화풍\"\n"
            "  codex_image.py --prompt-file prompt.txt -o ./images -n persona\n"
            "  codex_image.py \"같은 인물, 웃는 얼굴\" --ref ./images/persona.png\n"
            "  echo \"산길 아이콘\" | codex_image.py --count 3 --aspect square\n"
            "\n종료 코드: 0 성공, 2 입력 오류, 3 설치나 로그인 문제, 4 Codex 실행 실패, 5 이미지 없음, 6 시간 초과"
        ),
    )
    g = p.add_mutually_exclusive_group()
    g.add_argument("--prompt", help="그림 설명")
    g.add_argument("--prompt-file", help="그림 설명이 든 텍스트 파일")
    p.add_argument("prompt_pos", nargs="*", metavar="PROMPT", help="그림 설명(따옴표로 감쌈). 없으면 표준입력에서 읽음")
    p.add_argument("-o", "--output-dir", default=".", help="저장 폴더(기본: 현재 폴더)")
    p.add_argument("-n", "--output-name", default="generated_image", help="파일 이름(확장자 제외)")
    p.add_argument("--count", type=int, default=1, help="만들 장수(1 ~ 4, 기본 1)")
    p.add_argument("--aspect", choices=sorted(ASPECT_HINTS), help="구도 힌트(정확한 크기 보장 아님)")
    p.add_argument("--transparent", action="store_true", help="투명 배경 요청")
    p.add_argument("--ref", action="append", metavar="IMAGE", help="참고 또는 고칠 이미지(여러 번 지정 가능)")
    p.add_argument("--model", help="Codex 모델 지정(기본: Codex 설정값)")
    p.add_argument("--timeout", type=int, default=600, help="최대 대기 초(기본 600)")
    p.add_argument("--overwrite", action="store_true", help="같은 이름 파일 덮어쓰기(기본은 -v2로 따로 저장)")
    p.add_argument("--keep-all", action="store_true", help="요청보다 많이 만들어진 이미지도 모두 저장")
    p.add_argument("--codex-bin", help="codex 실행 파일 경로")
    p.add_argument("--check", action="store_true", help="설치와 구독 로그인 상태만 확인")
    p.add_argument("--json", action="store_true", help="결과를 JSON 한 줄로 출력")
    p.add_argument("-q", "--quiet", action="store_true", help="진행 메시지 숨김")
    p.add_argument("-v", "--verbose", action="store_true", help="Codex 응답 자세히 보기")
    args = p.parse_args(argv)
    if not 1 <= args.count <= 4:
        p.error("--count는 1 ~ 4 사이여야 해요")
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
