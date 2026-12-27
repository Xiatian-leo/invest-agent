"""命令行入口：check / run / schedule / chat / mail / backup / trade。"""
from __future__ import annotations

import argparse
import asyncio
import logging
import zipfile
from datetime import date, datetime, time, timedelta
from pathlib import Path

from . import __version__, llm
from .chat import chat_loop
from .clock import CN, HOLIDAYS_CN, is_trading_day, now_cn
from .config import ROOT, Job, Portfolio, Settings, load_env, load_portfolio, load_settings
from .market.snapshot import Snapshot, build_snapshot, collect_instruments
from .notify import Notifier
from .workflows import TITLES, run_job

log = logging.getLogger("invest_agent")


def _parse_hm(text: str) -> time:
    hour, minute = text.split(":")
    return time(int(hour), int(minute))


def _get_snapshot(args, settings: Settings, portfolio: Portfolio) -> Snapshot:
    if getattr(args, "snapshot", None):
        log.info("使用已保存的行情快照 %s", args.snapshot)
        return Snapshot.load(Path(args.snapshot))
    snapshot = build_snapshot(collect_instruments(settings, portfolio), root=settings.root, portfolio=portfolio)
    if getattr(args, "save_snapshot", None):
        snapshot.save(Path(args.save_snapshot))
        log.info("行情快照已保存到 %s", args.save_snapshot)
    if snapshot.errors:
        log.warning("%d 个标的取数失败：%s", len(snapshot.errors), "、".join(sorted(snapshot.errors)))
    return snapshot


def _check(settings: Settings, portfolio: Portfolio) -> int:
    from .config import active_directions

    # 附件转换的依赖是延迟导入的，缺了平时不报错、只会在真发附件时失败——提前探一下
    try:
        from .attachment import render_html  # noqa: F401
    except Exception as exc:
        print(f"注意：HTML 附件转换不可用（{type(exc).__name__}: {exc}）；重装依赖：pip install -e \".[dev]\"")

    policy = settings.risk_policy
    print(f"项目目录：{settings.root}")
    active = active_directions(settings, portfolio)
    names = "、".join(d.name + ("（候选）" if d.status == "watchlist" else "") for d in active)
    print(f"方向（持仓驱动）：{names or '无'}")
    if portfolio.holdings:
        held = {h.direction for h in portfolio.holdings if h.direction}
        parked = [d for d in settings.directions if d.id not in held and d.status != "inactive"]
        unknown = sorted({h.direction for h in portfolio.holdings if h.direction and not settings.direction(h.direction)})
        if parked:
            print(f"轮换候选（零持仓，不进日常分析）：{'、'.join(d.name for d in parked)}")
        if unknown:
            print(f"注意：持仓指向未定义的方向：{'、'.join(unknown)}（在 config.toml 里补上对应的 [[directions]] 段）")
    else:
        print("持仓：未录入（portfolio.toml），方向按代理标的分析；录入后只分析有持仓的方向")
    jobs = "；".join(f"{j.name or j.id} {j.schedule or ''}".strip() for j in settings.workflows.jobs if j.enabled and j.schedule)
    print(f"流程：{jobs or '无'}")
    print(f"风控数值：{policy.status}" + ("（还是建议初始值，确认后改成 confirmed）" if policy.status == "draft" else ""))
    if portfolio.holdings:
        ratio = f"{portfolio.account.invested_ratio:.0%}" if portfolio.account.invested_ratio is not None else "未填"
        print(f"持仓：{len(portfolio.holdings)} 只，总仓位 {ratio}")

    ready, status = llm.configure(settings)
    if ready:
        model = llm.model_name(settings)
        print(f"模型：{status}，模型名 {model or '未配置（用 SDK 内置默认）'}")
        if settings.llm.base_url and not settings.llm.model_name:
            print("  提示：用了自定义接口却没填 [llm] model，SDK 会拿内置默认的模型名去请求，大概率会失败。")
        try:
            print(f"模型连通性：正常，回复 {asyncio.run(llm.ping(model))!r}")
        except Exception as exc:  # 把真实错误原样告诉用户，方便判断是密钥、模型名还是协议不匹配
            print(f"模型连通性：失败 {type(exc).__name__}: {str(exc)[:400]}")
            if settings.llm.api == "responses":
                print('  提示：如果这个服务商不支持 Responses API，把 [llm] api 改成 "chat_completions"。')
    else:
        print(f"模型：{status}，将按模板版运行")

    try:
        snapshot = build_snapshot(collect_instruments(settings, portfolio), root=settings.root, portfolio=portfolio)
    except Exception as exc:
        print(f"行情：取数失败 {type(exc).__name__}: {exc}")
        return 1
    print(f"行情：取到 {len(snapshot.series)} 个标的，失败 {len(snapshot.errors)} 个")
    for symbol, error in sorted(snapshot.errors.items()):
        print(f"  失败 {symbol}: {error}")
    for symbol in ("000001.SS", "^HSI", "^GSPC", "512480.SS", "SMH"):
        series = snapshot.series.get(symbol)
        if series and series.market_time:
            when = datetime.fromtimestamp(series.market_time, CN).strftime("%m-%d %H:%M")
            print(f"  {series.name}: {series.price}（{when}，当日 {series.chg1:+.2%}）" if series.chg1 is not None else f"  {series.name}: {series.price}")
    return 0


def _run(args, settings: Settings, portfolio: Portfolio) -> int:
    if settings.job(args.job) is None:
        known = "、".join(j.id for j in settings.workflows.jobs)
        print(f"没有流程 {args.job!r}。可用：{known}")
        return 2
    snapshot = _get_snapshot(args, settings, portfolio)
    ready, status = llm.configure(settings)
    use_llm = ready and not args.no_llm
    if not ready and not args.no_llm:
        print(f"提示：{status}，这次按模板版运行。\n")
    result = asyncio.run(
        run_job(
            args.job, settings, portfolio, snapshot, use_llm=use_llm,
            model=llm.model_name(settings) if use_llm else None, ignore_deadline=args.ignore_deadline,
        )
    )
    notifier = Notifier(settings)
    path, email_report = notifier.deliver(settings.job(args.job), result, ignore_deadline=args.ignore_deadline)
    print(result.markdown)
    if email_report:
        print(f"\n邮件：{email_report.detail}")
    print(f"\n报告已保存：{path}")
    return 0


def _next_run(now: datetime, jobs: list[Job]) -> tuple[datetime, Job | None]:
    """算下一次运行点：当天开市且还有没到点的流程 → 最近一个；否则 → 下一个开市日的 00:01（job=None，醒来看表）。"""
    if is_trading_day(now.date()):
        upcoming = sorted(((_parse_hm(j.schedule), j) for j in jobs), key=lambda pair: pair[0])
        upcoming = [(at, job) for at, job in upcoming if at > now.time()]
        if upcoming:
            at, job = upcoming[0]
            return datetime.combine(now.date(), at, tzinfo=CN), job
    following = now.date() + timedelta(days=1)
    while not is_trading_day(following):
        following += timedelta(days=1)
    return datetime.combine(following, time(0, 1), tzinfo=CN), None


async def _schedule(settings: Settings, portfolio: Portfolio, use_llm: bool) -> None:
    model = llm.model_name(settings) if use_llm else None
    jobs = [j for j in settings.workflows.jobs if j.enabled and j.schedule]
    skipped = [j.name or j.id for j in settings.workflows.jobs if j.enabled and j.interval_minutes]
    if skipped:
        print(f"按间隔运行的流程本版本还没有实现，先跳过：{'、'.join(skipped)}")
    if not jobs:
        print("config.toml 里没有配置带时间的流程。")
        return
    covered = max(HOLIDAYS_CN)
    print(f"交易日历：休市表覆盖到 {covered:%Y-%m-%d}", flush=True)
    if covered < now_cn().date() + timedelta(days=365):
        print(f"注意：休市表只到 {covered:%Y-%m-%d}，之后的法定节假日会照常触发；国务院发布次年安排后更新 clock.py 并 restart", flush=True)
    notifier = Notifier(settings)
    while True:
        now = now_cn()
        run_at, job = _next_run(now, jobs)
        if job is None:
            why = "休市" if not is_trading_day(now.date()) else "今天没有待运行的流程"
            print(f"[{now:%m-%d %H:%M}] {why}，{run_at:%m-%d %H:%M} 再看", flush=True)
        else:
            print(f"[{now:%m-%d %H:%M}] 下一次：{job.name or job.id} {run_at:%m-%d %H:%M}", flush=True)
        await asyncio.sleep(max(1.0, (run_at - now).total_seconds()))
        if job is None:
            continue
        snapshot = build_snapshot(collect_instruments(settings, portfolio), root=settings.root, portfolio=portfolio)
        result = await run_job(job.id, settings, portfolio, snapshot, use_llm=use_llm, model=model)
        path, email_report = notifier.deliver(job, result)
        line = f"[{now_cn():%H:%M}] {job.name or job.id}：{result.headline}\n  报告：{path}"
        if email_report:
            line += f"\n  邮件：{email_report.detail}"
        print(line, flush=True)


def _mail(args, settings: Settings) -> int:
    """发一封测试邮件。优先用 --snapshot 生成一份模板版报告，否则找今天最近一次的记录。"""
    import json

    from .notify import _rules_digest_for, build_email_body, build_email_subject, send_email
    from .workflows import RunResult, run_job

    result = None
    if getattr(args, "snapshot", None):
        portfolio = load_portfolio(settings.root)
        snapshot = Snapshot.load(Path(args.snapshot))
        result = asyncio.run(run_job("preclose_advice", settings, portfolio, snapshot, use_llm=False))
        report_path = settings.root / "reports" / result.payload["date"] / f"{result.job_id}.md"
    else:
        day = now_cn().strftime("%Y-%m-%d")
        folder = settings.root / "journal" / day
        report_path = None
        for path in sorted(folder.glob("*.json"), reverse=True):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            candidate = settings.root / "reports" / payload.get("date", day) / f"{payload.get('job')}.md"
            if candidate.exists():
                report_path = candidate
            result = RunResult(
                job_id=payload.get("job", "preclose_advice"), markdown="", headline=payload.get("headline", ""),
                llm_used=payload.get("llm_used", False), notes=payload.get("notes", []), payload=payload,
            )
            break
    if result is None:
        print("没有可用的报告记录。先用 --snapshot 指定行情快照，或先运行一次流程。")
        return 2

    rules_digest = _rules_digest_for(result)
    print(f"主题：{build_email_subject(result)}\n\n{build_email_body(result, rules_digest)}")
    if args.dry_run:
        print("\n（--dry-run：只打印，未发送）")
        return 0
    report = send_email(settings, result, rules_digest, force=True, report_md_path=report_path)  # 测试命令不受开关限制
    print(f"\n邮件：{report.detail}")
    return 0 if report.ok else 1


def _backup(args, settings: Settings) -> int:
    """把不进 git 的状态打包成 zip：data/、journal/、config.toml、portfolio.toml（.env 默认不带）。"""
    if args.keep < 1:
        print("--keep 至少为 1。")
        return 2
    backups = settings.root / "backups"
    backups.mkdir(exist_ok=True)
    names = ["data", "journal", "config.toml", "portfolio.toml"] + ([".env"] if args.with_env else [])
    final = backups / f"invest-backup-{now_cn():%Y%m%d-%H%M%S}.zip"
    staging = final.with_suffix(".part")
    count, skipped = 0, []
    try:
        with zipfile.ZipFile(staging, "w", zipfile.ZIP_DEFLATED) as zf:
            for name in names:
                src = settings.root / name
                if src.is_file():
                    zf.write(src, name)
                    count += 1
                elif src.is_dir():
                    for file in sorted(src.rglob("*")):
                        if file.is_file():
                            zf.write(file, file.relative_to(settings.root))
                            count += 1
                else:
                    skipped.append(name)
    except Exception:
        staging.unlink(missing_ok=True)  # 打包失败不留半截 zip 冒充备份
        raise
    staging.replace(final)
    history = [z for z in sorted(backups.glob("invest-backup-*.zip")) if z.is_file() and z != final]
    pruned = history[: max(0, len(history) + 1 - args.keep)]  # 刚生成的 final 永不在此列
    for old in pruned:
        old.unlink()
    if skipped:
        print(f"没有这些源，跳过：{'、'.join(skipped)}")
    if count == 0:
        final.unlink(missing_ok=True)
        print("一个文件都没备上（全新克隆先跑一次 invest run 再备份）。")
        return 1
    print(f"备份 {count} 个文件 → {final}（{final.stat().st_size / 1024:.0f} KB，保留最近 {args.keep} 份）")
    if pruned:
        print(f"清理旧备份：{'、'.join(old.name for old in pruned)}")
    return 0


def _trade(args, settings: Settings) -> int:
    """记一笔交易并同步持仓：买入按金额自动换份额，卖出按份额。"""
    from .trade import latest_nav, record_buy, record_sell

    price, nav_date = args.price, ""
    if price is None:
        cached = latest_nav(settings.root, args.ticker)
        if cached is None:
            print(f"没有 {args.ticker} 的缓存净值；场内标的或首次使用请用 --price 指定成交价。")
            return 2
        price, nav_date = cached
        print(f"用缓存净值 {price:g}（{nav_date}）作成交价；确认单出来后若不一致，直接改 portfolio.toml 里这笔 trades 和持仓两处。")
    day = date.fromisoformat(args.date) if args.date else now_cn().date()
    src = f"（净值日期 {nav_date}）" if nav_date else ""
    try:
        if args.trade_side == "buy":
            result = record_buy(settings.root, args.ticker, args.amount, price, day, args.note)
            print(f"买入 {args.ticker} {args.amount:g} 元 ÷ {price:g}{src} = {result['trade_shares']:g} 份")
        else:
            result = record_sell(settings.root, args.ticker, args.shares, price, day, args.note)
            print(f"卖出 {args.ticker} {args.shares:g} 份 × {price:g}{src}")
    except ValueError as exc:
        print(f"没记上：{exc}")
        return 2
    if result["cost"] is not None:
        print(f"持仓更新：{result['shares']:g} 份，摊薄成本 {result['cost']:g}")
    else:
        print(f"持仓更新：{result['shares']:g} 份")
    print("已写入 portfolio.toml（trades 追加一笔；持仓 shares/cost 与 as_of 同步，注释保留）。")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="invest", description="个人投资咨询 agent")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="自检：配置、持仓、模型、行情")
    run = sub.add_parser("run", help="运行一个流程并生成报告")
    run.add_argument("job", help="流程 id：morning_brief / preclose_advice / after_close_review")
    run.add_argument("--no-llm", action="store_true", help="只用模板版，不调用模型")
    run.add_argument("--ignore-deadline", action="store_true", help="忽略 14:55 截止时间：过点也照常发邮件、模型用满预算（手动补跑用）")
    run.add_argument("--snapshot", type=Path, help="使用已保存的行情快照，不再取数")
    run.add_argument("--save-snapshot", type=Path, help="把这次的行情快照存到这个文件")
    sub.add_parser("schedule", help="按 config.toml 的时间表常驻运行")
    mail = sub.add_parser("mail", help="发一封测试邮件，验证 SMTP 配置")
    mail.add_argument("--snapshot", type=Path, help="用已保存的行情快照生成一封示例报告（不落盘），默认用最近一次的报告")
    mail.add_argument("--dry-run", action="store_true", help="只打印邮件内容，不真的发送")
    chat = sub.add_parser("chat", help="交互问答（需要模型）")
    chat.add_argument("--snapshot", type=Path, help="使用已保存的行情快照，不再取数")
    backup = sub.add_parser("backup", help="备份不进 git 的状态（data/、journal/、config.toml、portfolio.toml）")
    backup.add_argument("--keep", type=int, default=10, help="保留最近几份，更早的删掉（默认 10）")
    backup.add_argument("--with-env", action="store_true", help="把 .env（含密钥）也打进备份，默认不打")
    trade = sub.add_parser("trade", help="记一笔交易并同步持仓：买入按金额自动换份额（÷确认净值），卖出按份额")
    side = trade.add_subparsers(dest="trade_side", required=True)
    buy = side.add_parser("buy", help="记一笔买入：份额 = 金额 ÷ 成交价")
    buy.add_argument("ticker", help="基金代码（要已在 portfolio.toml 的持仓里）")
    buy.add_argument("amount", type=float, help="买入金额（元）")
    sell = side.add_parser("sell", help="记一笔卖出：按份额")
    sell.add_argument("ticker")
    sell.add_argument("shares", type=float, help="卖出份额（App 确认单上的精确份数）")
    for p in (buy, sell):
        p.add_argument("--price", type=float, help="成交价/确认净值；不填则用场外基金缓存的最新净值")
        p.add_argument("--date", help="交易日 YYYY-MM-DD，默认今天（北京时间）")
        p.add_argument("--note", default="", help="备注（如：轮换、加仓）")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # 每个标的一条请求日志太吵
    if args.command == "backup":  # 备份不该依赖被备份的配置能不能读
        try:
            settings = load_settings()
        except Exception:
            settings = Settings(root=ROOT)
            print("提示：config.toml / portfolio.toml 读取失败，按项目目录直接备份。")
        return _backup(args, settings)
    settings = load_settings()
    portfolio = load_portfolio(settings.root)
    load_env(settings.root)

    if args.command == "check":
        return _check(settings, portfolio)
    if args.command == "run":
        return _run(args, settings, portfolio)
    if args.command == "schedule":
        ready, status = llm.configure(settings)
        if not ready:
            print(f"提示：{status}，定时任务按模板版运行。")
        try:
            asyncio.run(_schedule(settings, portfolio, ready))
        except KeyboardInterrupt:
            print("\n已停止。")
        return 0
    if args.command == "chat":
        ready, status = llm.configure(settings)
        if not ready:
            print(f"交互问答需要模型：{status}")
            return 2
        snapshot = _get_snapshot(args, settings, portfolio)
        try:
            asyncio.run(chat_loop(settings, portfolio, snapshot, model=llm.model_name(settings)))
        except KeyboardInterrupt:
            print("\n已退出。")
        return 0
    if args.command == "mail":
        return _mail(args, settings)
    if args.command == "trade":
        return _trade(args, settings)
    return 1
