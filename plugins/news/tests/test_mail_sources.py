import asyncio
import json
import os
from threading import Event
from uuid import uuid4
import httpx
import pytest
from backend.errors import PermissionDeniedError, ResourceValidationError
from backend.node_resources import ResourceActionRequest, invoke_resource_action
from backend.world.models import CardCreate, CardPatch, EdgeCreate
from open_agent_world.plugin_api import DataQuery, NodeResourceContext
from oaw_pack_news_agents import PREFIX, credentials, models, sources, store
from oaw_pack_news_agents.service import MAIL
from test_workflow import action, setup, wait_job


@pytest.mark.parametrize("outcome,expected", [("accepted", "accepted"), ("partial", "partial"), ("uncertain", "uncertain"), ("rejected", "failed"), ("login_failed", "failed")])
@pytest.mark.asyncio
async def test_mail_snapshot_confirmation_idempotence_and_outcomes(environment, monkeypatch, outcome, expected):
    import smtplib
    services, business, library, source, agent, edge = await setup(environment)
    recipients = ["reader@example.invalid", "refused@example.invalid"] if outcome == "partial" else ["reader@example.invalid"]
    mail = await services.create_card(CardCreate(type=PREFIX + ".mail", config={"host": "smtp.example.invalid", "sender": "sender@example.invalid", "recipients": recipients}))
    connection = await services.create_edge(EdgeCreate(source=mail.id, target=library.id, relationship=MAIL))
    with store.connect(business.entry(library.id)["path"]) as db:
        store.put(db, "report", {"id": "report1", "headline": "日报标题", "content": "只属于此新闻库的日报原文。", "start": "2026-10-24", "end": "2026-10-24", "created_at": store.now()})
    preview = await action(services, mail, "preview_mail", library_id=library.id, report_id="report1")
    seen = []
    monkeypatch.setattr(credentials, "resolve", lambda *a: "test-secret-not-real")
    class SMTP:
        def __init__(self, *a, **kw): pass
        def login(self, user, password):
            assert password == "test-secret-not-real"
            if outcome == "login_failed": raise smtplib.SMTPAuthenticationError(535, b"private password must not echo")
        def mail(self, sender): return (250, b"OK")
        def rcpt(self, recipient): return (550 if recipient.startswith("refused") else 250, b"reply")
        def data(self, message):
            from email import message_from_bytes
            parsed = message_from_bytes(message)
            plain = parsed.get_payload(0).get_payload(decode=True).decode("utf-8")
            html = parsed.get_payload(1).get_payload(decode=True).decode("utf-8")
            assert parsed.is_multipart() and "只属于此新闻库" in html
            seen.append((plain, {}))
            if outcome == "uncertain": raise TimeoutError("private-server-error")
            if outcome == "rejected": raise smtplib.SMTPDataError(550, b"private-server-error")
            return (250, b"OK")
        def close(self): pass
    monkeypatch.setattr("oaw_pack_news_agents.service.smtplib.SMTP_SSL", SMTP)
    with pytest.raises(PermissionDeniedError):
        await action(services, mail, "send_mail", preview_id=preview["id"], request_id=uuid4().hex)
    args = {"preview_id": preview["id"], "request_id": uuid4().hex}
    sent = await action(services, mail, "send_mail", confirmed=True, **args)
    await wait_job(business, mail.id)
    duplicate = await action(services, mail, "send_mail", confirmed=True, **args)
    assert duplicate["id"] == sent["id"]
    delivery = (await action(services, mail, "mail_status"))["deliveries"][0]
    assert delivery["status"] == expected
    assert "private" not in json.dumps(delivery) and "test-secret" not in json.dumps(delivery)
    assert len(seen) == (0 if outcome == "login_failed" else 1)
    if seen:
        assert "只属于此新闻库" in seen[0][0]
        assert delivery["recipients"] == recipients
    await services.delete_edge(connection.id)
    with pytest.raises(PermissionDeniedError):
        await action(services, mail, "preview_mail", library_id=library.id, report_id="report1")


@pytest.mark.asyncio
async def test_mail_changed_config_and_cross_library_access(environment):
    services, business, library, source, agent, edge = await setup(environment)
    mail = await services.create_card(CardCreate(type=PREFIX + ".mail", config={"host": "smtp.example.invalid", "sender": "s@example.invalid", "recipients": ["r@example.invalid"]}))
    await services.create_edge(EdgeCreate(source=mail.id, target=library.id, relationship=MAIL))
    with store.connect(business.entry(library.id)["path"]) as db:
        store.put(db, "report", {"id": "r", "headline": "日报", "content": "原文", "start": "2026-10-24", "end": "2026-10-24", "created_at": store.now()})
    preview = await action(services, mail, "preview_mail", library_id=library.id, report_id="r")
    await services.update_card(mail.id, CardPatch(config={"recipients": ["changed@example.invalid"]}))
    with pytest.raises(ResourceValidationError, match="重新预览"):
        await action(services, mail, "send_mail", confirmed=True, preview_id=preview["id"], request_id=uuid4().hex)
    other = await services.create_card(CardCreate(type=PREFIX + ".library"))
    with pytest.raises(PermissionDeniedError):
        await action(services, mail, "preview_mail", library_id=other.id, report_id="r")
    with pytest.raises(PermissionDeniedError):
        await invoke_resource_action(services, library.id, "read", ResourceActionRequest(arguments={"schema_id": "reports"}), data_reader=other.id)
    dataset = await invoke_resource_action(services, library.id, "read", ResourceActionRequest(arguments={"schema_id": "reports", "columns": ["id", "headline"]}), data_reader=mail.id)
    assert dataset["rows"] == [["r", "日报"]]


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")
def test_credentials_encrypted_and_actor_guard(environment):
    services, business = environment
    raw = "fake-local-secret-for-tests"
    # Use a directory inside the isolated profile; no user credential is read.
    path = services.settings.data_root / "fake-mail"
    path.mkdir()
    credentials.save(path, raw)
    assert raw.encode() not in (path / "smtp.dpapi").read_bytes()
    assert credentials.resolve(path, None, "UNUSED") == raw
    with pytest.raises(PermissionDeniedError):
        business.save_secret(NodeResourceContext("none", path, Event(), actor_id="agent"), {"value": raw})


def test_fixed_sources_dates_html_and_pagination():
    first, before = models.Window(start="2026-10-24", end="2026-10-24").bounds()
    requests = []
    def transport(request):
        requests.append(request)
        if request.url.host == "aiera.com.cn":
            return httpx.Response(200, json={"abc123": {"t": "标题", "ymd": "2026-10-24", "hm": "09:00", "d": ["摘要"], "b": [["p", "正文"]]}, "abc124": {"t": "昨天", "ymd": "2026-10-23", "hm": "23:59"}})
        page = int(request.url.params["page"])
        return httpx.Response(200, headers={"X-WP-TotalPages": "2"}, json=[{"id": page * 100 + i, "date_gmt": "2026-10-24T01:00:00", "link": f"https://www.qbitai.com/{page}/{i}", "title": {"rendered": "标题"}, "excerpt": {"rendered": "摘要"}, "content": {"rendered": "<p>正文</p><script>危险脚本</script>"}} for i in range(20)])
    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        articles, stats = sources.collect({"source": "aiera", "limit": 20}, first, before, Event(), client=client)
        assert len(articles) == 1 and articles[0]["body"] == "正文" and stats["scanned"] == 2
        articles, stats = sources.collect({"source": "qbitai", "limit": 25}, first, before, Event(), client=client)
        assert len(articles) == 25 and "危险脚本" not in articles[0]["body"]
        assert [str(r.url.host) for r in requests] == ["aiera.com.cn", "www.qbitai.com", "www.qbitai.com"]
        cancelled = Event(); cancelled.set()
        with pytest.raises(InterruptedError):
            sources.collect({"source": "aiera", "limit": 20}, first, before, cancelled, client=client)


@pytest.mark.asyncio
async def test_restart_marks_task_and_network_outcomes_without_replay(environment):
    from oaw_pack_news_agents.lifecycle import Lifecycle
    from test_workflow import seed, task
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library)
    work = await task(services, library, agent)
    entry = business.entry(library.id)
    with store.connect(entry["path"]) as db:
        store.put(db, "batch", {"id": "interrupted-batch", "status": "running"})
        store.put(db, "delivery", {"id": "uncertain-delivery", "status": "sending", "phase": "smtp_submission"})
    # Actual public lifecycle hook; all recovery is on the isolated ledger.
    await Lifecycle(business).on_startup(services._node_lifecycle_context(), library)
    with store.connect(entry["path"]) as db:
        assert store.get(db, "task", work["id"])["status"] == "paused"
        assert store.get(db, "batch", "interrupted-batch")["status"] == "interrupted"
        assert store.get(db, "delivery", "uncertain-delivery")["status"] == "uncertain"
