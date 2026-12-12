"""采集 docs/screenshots/ 三张真实运行截图。

使用 Playwright headless Chromium；需先运行 data/seed_demo_data.py 准备 SQLite。

输出
----
- docs/screenshots/01-patient-list.png         患者列表起始态（空 DB）
- docs/screenshots/02-timeline-with-alert.png   24h 多药时序 + ≥30% 警示色
- docs/screenshots/03-fhir-preview-confirmed.png  FHIR 预览 + 确认/失败状态
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parent.parent
_SRC = _ROOT / "src"
sys.path.insert(0, str(_SRC))
os.environ.setdefault("BIND_HOST", "127.0.0.1")
os.environ.setdefault("BIND_PORT", "8765")

from playwright.sync_api import sync_playwright  # noqa: E402

URL = "http://127.0.0.1:8767"
EMPTY_URL = "http://127.0.0.1:8766"
OUT_DIR = _ROOT / "docs" / "screenshots"
OUT_DIR.mkdir(parents=True, exist_ok=True)
SEED_DB_PATH = _ROOT / "data" / "_seed_demo.db"


def _wait_for_server(p: Any, url: str, timeout: float = 15.0) -> None:
    """轮询直到 / 响应 200。"""
    import urllib.request

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.5) as r:
                if r.status == 200:
                    return
        except Exception:
            time.sleep(0.3)
    raise RuntimeError(f"server not up: {url}")


def capture(
    p: Any,
    *,
    page_url: str,
    out_path: Path,
    wait_selector: str,
    post_wait_ms: int = 800,
    click_selector: str | None = None,
    pre_clicks: list[tuple[str, int]] | None = None,
) -> None:
    """等待 wait_selector 出现，按 pre_clicks 顺序点击并等待，最后点击 click_selector（若有），截图。

    pre_clicks 用于「先把患者加载进来、确认状态就绪、再点某行」的链式触发；
    若 pre_clicks 为空且 click_selector 也不给，则仅等待 wait_selector 与 post_wait_ms。
    """
    browser = p.chromium.launch()
    ctx = browser.new_context(
        viewport={"width": 1440, "height": 900},
        device_scale_factor=1,
    )
    page = ctx.new_page()
    page.goto(page_url, wait_until="domcontentloaded")
    page.wait_for_selector(wait_selector, timeout=10_000)
    for sel, wait_ms in pre_clicks or []:
        page.click(sel, timeout=5_000)
        page.wait_for_timeout(wait_ms)
    if click_selector:
        page.click(click_selector, timeout=5_000)
        page.wait_for_timeout(post_wait_ms)
    else:
        page.wait_for_timeout(post_wait_ms)
    page.screenshot(path=str(out_path), full_page=False)
    print(f"saved {out_path}")
    browser.close()


def screenshot_empty_state(p: Any, empty_db_path: str) -> None:
    """截图 01：起始态（无任何 merged_event → 患者列表「暂无患者」空态）。"""
    from icu_polypharmacy_timeline import db
    from icu_polypharmacy_timeline import config as cfg_mod
    from icu_polypharmacy_timeline.web.server import create_app

    cfg_mod.reset_for_tests()
    db._reset_for_tests(empty_db_path)
    db.init_db(db_path=empty_db_path)

    # 单独开 8766 端口，避开 seed 服务的 8765
    os.environ["BIND_PORT"] = "8766"
    cfg_mod.reset_for_tests()
    app2 = create_app(db_path=empty_db_path)
    cfg = cfg_mod.get_config()
    import uvicorn
    import threading

    config = uvicorn.Config(
        app2, host="127.0.0.1", port=cfg.web.bind_port, log_level="warning"
    )
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    _wait_for_server(p, "http://127.0.0.1:8766", timeout=8.0)
    try:
        capture(
            p,
            page_url="http://127.0.0.1:8766/",
            out_path=OUT_DIR / "01-patient-list.png",
            wait_selector="#state-container.state-empty",
            post_wait_ms=600,
        )
    finally:
        server.should_exit = True
        t.join(timeout=3)


def screenshot_timeline_and_fhir(p: Any, seeded_db_path: str) -> None:
    """截图 02 + 03：起一个带 seed 数据的 uvicorn 进程（端口 8767），连续截两张。"""
    import uvicorn
    import threading

    from icu_polypharmacy_timeline import config as cfg_mod
    from icu_polypharmacy_timeline.web.server import create_app

    # 关键：run_seed() 已经在 main() 里写入 6 条 merged_event；
    # 这里 *不要* 再调 db._reset_for_tests() / init_db() —— 会清空种子数据，
    # 导致 /patients 返回空、#patientList li[data-pid] 永远等不到。
    os.environ["BIND_PORT"] = "8767"
    cfg_mod.reset_for_tests()
    app = create_app(db_path=seeded_db_path)
    cfg = cfg_mod.get_config()
    config = uvicorn.Config(
        app, host="127.0.0.1", port=cfg.web.bind_port, log_level="warning"
    )
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    _wait_for_server(p, URL, timeout=8.0)
    try:
        # 02：时间轴 + 警示色
        capture(
            p,
            page_url=f"{URL}/",
            out_path=OUT_DIR / "02-timeline-with-alert.png",
            wait_selector="#patientList li[data-pid]",
            post_wait_ms=300,
            click_selector="#patientList li[data-pid]",
        )

        # 03：FHIR 预览 + 状态徽标
        # 顺序：先点患者（加载时间轴）→ 等行渲染 → 再点一个非警示行（避免和截图 02 同一红条）
        capture(
            p,
            page_url=f"{URL}/",
            out_path=OUT_DIR / "03-fhir-preview-confirmed.png",
            wait_selector="#patientList li[data-pid]",
            post_wait_ms=900,
            click_selector=".timeline-row:not(.alert)",
            pre_clicks=[("#patientList li[data-pid]", 800)],
        )
    finally:
        server.should_exit = True
        t.join(timeout=3)


def main() -> None:
    # 重新走一遍 seed_demo_data 拿稳定路径
    from seed_demo_data import main as run_seed
    seeded_db_path = run_seed()
    seeded_db_path = str(seeded_db_path)

    # 临时空 DB（用于截 01）
    empty_db = tempfile.NamedTemporaryFile(
        suffix=".db", delete=False, prefix="icu_empty_"
    )
    empty_db.close()
    empty_db_path = empty_db.name

    with sync_playwright() as p:
        screenshot_empty_state(p, empty_db_path)
        screenshot_timeline_and_fhir(p, seeded_db_path)

    print("done; outputs in", OUT_DIR)


if __name__ == "__main__":
    main()
