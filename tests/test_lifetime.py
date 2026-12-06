from freee_tag_switcher.lifetime import BrowserLifetime


def test_last_connection_and_reload_grace():
    now = [0]
    life = BrowserLifetime(clock=lambda: now[0])
    idle = lambda: False
    assert not life.ready(idle)  # ブラウザ初回起動待ち
    with life.connected():
        with life.connected():
            pass
        now[0] = 10
        assert not life.ready(idle)
    now[0] = 14
    assert not life.ready(idle)
    with life.connected():  # 再読み込み
        now[0] = 30
        assert not life.ready(idle)
    now[0] = 37
    assert not life.ready(lambda: True)  # 更新中・認可待ち
    assert life.ready(idle)


def test_stream_requires_local_session_and_token():
    from freee_tag_switcher.app import HOST, PORT, app
    with app.test_client() as client:
        assert client.get("/api/browser-connection", base_url=f"http://{HOST}:{PORT}").status_code == 403


def test_worker_remains_active_until_history_is_saved(monkeypatch):
    from freee_tag_switcher import jobs
    job = jobs.Job("apply", 1, [], True)
    monkeypatch.setattr(jobs, "_active", job)
    active_during_save = []
    monkeypatch.setattr(jobs.store, "set_summary",
                        lambda *args: active_during_save.append(jobs.is_running()))
    jobs._run(None, job, None)
    assert active_during_save == [True]
    assert not jobs.is_running()
