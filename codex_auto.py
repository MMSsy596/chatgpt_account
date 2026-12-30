#!/usr/bin/env python3
"""Run Codex CLI with automatic account rotation, resume previous chat, and wait-for-reset."""

from __future__ import annotations

import argparse
import pathlib
import re
import shutil
import subprocess
import sys
import time

ROOT_DIR = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT_DIR))
import manager  # noqa: E402

LIMIT_PATTERNS = re.compile(
    r"(usage limit|usage_limit_reached|rate limit|quota exceeded|too many requests|429\b|hit your .*limit|out of credits|limit reached)",
    re.IGNORECASE,
)

SESSION_ID_RE = re.compile(
    r"(?:session[_\s-]?id|thread[_\s-]?id)\s*[:=]\s*([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)


def fmt_duration(seconds: int) -> str:
    s = max(0, int(seconds))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}g{m:02d}p{sec:02d}s"
    if m:
        return f"{m}p{sec:02d}s"
    return f"{sec}s"


def countdown_sleep(seconds: int, label: str) -> None:
    remaining = max(1, int(seconds))
    while remaining > 0:
        step = min(15, remaining)
        sys.stdout.write(f"\r[codex-auto] {label} • còn {fmt_duration(remaining)}...   ")
        sys.stdout.flush()
        time.sleep(step)
        remaining -= step
    sys.stdout.write("\r" + " " * 78 + "\r")
    sys.stdout.flush()


def build_resume_cmd(codex_bin: str, is_exec: bool, session_id: str | None, continue_prompt: str) -> list[str]:
    if is_exec:
        target = session_id if session_id else "--last"
        return [codex_bin, "exec", "resume", target, continue_prompt]
    target = session_id if session_id else "--last"
    return [codex_bin, "resume", target, continue_prompt]


def parse_args(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(
        prog="codex-auto",
        description="Chạy Codex CLI có tự động xoay tài khoản, tiếp tục đoạn chat cũ, và chờ hồi quota.",
    )
    parser.add_argument("--max-rotations", type=int, default=10, help="Số lần xoay tối đa (0 = không giới hạn).")
    parser.add_argument("--wait-fallback", type=int, default=300, help="Thời gian chờ mặc định (giây) nếu không lấy được reset_after_seconds.")
    parser.add_argument("--max-wait", type=int, default=0, help="Tổng thời gian chờ tối đa (giây, 0 = chờ đến khi hồi).")
    parser.add_argument(
        "--continue-prompt",
        default="Tiếp tục công việc đang dở ở bước vừa rồi.",
        help="Prompt gửi khi tiếp tục đoạn chat cũ sau khi xoay tài khoản.",
    )
    # Parse known flags before passing everything else straight to `codex`
    ns, rest = parser.parse_known_args(argv)
    return ns, rest


def main() -> int:
    ns, codex_args = parse_args(sys.argv[1:])
    if not codex_args:
        print("[codex-auto] Cách dùng:")
        print('  codex-auto.bat exec "yêu cầu của bạn"')
        print('  codex-auto.bat --max-rotations 0 --wait-fallback 300 exec "yêu cầu"')
        print('  codex-auto.bat --continue-prompt "Làm tiếp bước dang dở" exec resume --last')
        return 2

    codex_bin = shutil.which("codex")
    if not codex_bin:
        print("[LOI] Không tìm thấy lệnh 'codex' trong PATH.")
        return 1

    is_exec = codex_args[0] == "exec"
    cmd = [codex_bin, *codex_args]
    rotations = 0
    total_waited = 0
    last_session_id: str | None = None

    try:
        while True:
            print(f"[codex-auto] Đang chạy: {' '.join(cmd)}")
            captured_tail: list[str] = []
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            assert proc.stdout is not None
            for line in proc.stdout:
                sys.stdout.write(line)
                sys.stdout.flush()
                m = SESSION_ID_RE.search(line)
                if m:
                    last_session_id = m.group(1)
                captured_tail.append(line)
                if len(captured_tail) > 60:
                    captured_tail.pop(0)

            rc = proc.wait()
            if rc == 0:
                return 0

            tail_text = "".join(captured_tail)
            if not LIMIT_PATTERNS.search(tail_text):
                return rc

            if ns.max_rotations > 0 and rotations >= ns.max_rotations:
                print(f"[codex-auto] Đã xoay tối đa {ns.max_rotations} lần. Dừng.")
                return rc

            rotations += 1
            print(f"\n[codex-auto] Phát hiện giới hạn quota/rate limit. Đang tìm tài khoản thay thế (lần {rotations})...")

            ok, msg, picked = manager.rotate_now(reason="codex-auto: limit", check_fresh=True)
            if not ok or not picked:
                # No other account available right now -> wait for shortest reset, then reuse immediately
                while True:
                    wait_s, wait_acc, wait_lbl = manager.get_next_reset_wait_seconds()
                    if wait_s is None:
                        wait_s = max(30, ns.wait_fallback)
                        label = "Chưa rõ giờ reset, chờ rồi kiểm tra lại"
                    else:
                        label = f"Hết tài khoản • chờ '{wait_acc}' hồi {wait_lbl}"

                    if ns.max_wait > 0 and (total_waited + wait_s) > ns.max_wait:
                        print(f"[codex-auto] Thời gian chờ ({fmt_duration(wait_s)}) vượt --max-wait ({fmt_duration(ns.max_wait)}). Dừng.")
                        return rc

                    print(f"[codex-auto] {label} (dự kiến {fmt_duration(wait_s)}). Nhấn Ctrl+C để dừng.")
                    countdown_sleep(wait_s, label)
                    total_waited += wait_s

                    # Re-check pool including current account in case it just reset
                    target, detail = manager.choose_next_account(check_fresh=True, allow_current_if_viable=True)
                    if target is not None:
                        sw_ok, sw_msg = manager.switch_to_account(target["name"], reason=f"codex-auto: đã hồi • {detail}")
                        if sw_ok:
                            picked = target["name"]
                            print(f"[codex-auto] Đã hồi quota! Dùng lại '{picked}' và tiếp tục đoạn chat cũ...")
                            break
                        print(f"[codex-auto] Chuyển tài khoản lỗi: {sw_msg}")
                    else:
                        print(f"[codex-auto] Kiểm tra lại: {detail} — tiếp tục chờ.")
            else:
                print(f"[codex-auto] Đã chuyển sang '{picked}'. Tự động tiếp tục đoạn chat cũ...")

            cmd = build_resume_cmd(codex_bin, is_exec, last_session_id, ns.continue_prompt)
    except KeyboardInterrupt:
        print("\n[codex-auto] Đã dừng theo yêu cầu (Ctrl+C).")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
