"""Comprehensive contract, unit, realtime (50 clients < 1s), and replay test suite."""

import asyncio
import json
import os
import tempfile
import threading
import time
import unittest

import httpx
import uvicorn
import websockets

from app import config, cricket, db, main, simulator


class UnitScoringTests(unittest.TestCase):
    def test_prediction_scoring_rules(self):
        self.assertEqual(cricket.score_prediction("0-5", 3), (10, "0-5"))
        self.assertEqual(cricket.score_prediction("6-10", 5), (3, "0-5"))
        self.assertEqual(cricket.score_prediction("11+", 4), (0, "0-5"))
        self.assertEqual(cricket.score_prediction("6-10", 10), (10, "6-10"))
        self.assertEqual(cricket.score_prediction("0-5", 12), (0, "11+"))
        self.assertEqual(cricket.score_prediction("6-10", 14), (3, "11+"))
        self.assertEqual(cricket.score_prediction("11+", 15), (10, "11+"))

    def test_overs_format_legal_balls_only(self):
        self.assertEqual(cricket.format_overs(0), "0.0")
        self.assertEqual(cricket.format_overs(5), "0.5")
        self.assertEqual(cricket.format_overs(6), "1.0")
        self.assertEqual(cricket.format_overs(14), "2.2")


class LiveServerContractTests(unittest.TestCase):
    """Runs the real FastAPI + Uvicorn server in a background thread on an ephemeral port."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        os.environ["KRIKBUZZ_DB_PATH"] = os.path.join(cls._tmp.name, "test.db")
        config.SIM_ENABLED = False
        db.reset_conn(os.environ["KRIKBUZZ_DB_PATH"])
        main._chat_timestamps.clear()

        cls.port = 18765
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.ws_url = f"ws://127.0.0.1:{cls.port}/ws?matchId=demo"

        cfg = uvicorn.Config(main.app, host="127.0.0.1", port=cls.port, log_level="error")
        cls.server = uvicorn.Server(cfg)
        cls.thread = threading.Thread(target=cls.server.run, daemon=True)
        cls.thread.start()

        # Wait for health endpoint
        deadline = time.time() + 8.0
        while time.time() < deadline:
            try:
                r = httpx.get(f"{cls.base_url}/api/health", timeout=1.0)
                if r.status_code == 200:
                    break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("Test server failed to start")

        cls.client = httpx.Client(base_url=cls.base_url, timeout=5.0)

    @classmethod
    def tearDownClass(cls):
        cls.client.close()
        cls.server.should_exit = True
        cls.thread.join(timeout=4.0)
        db.reset_conn()
        cls._tmp.cleanup()

    def _signup_and_login(self, email: str, password: str, name: str):
        r = self.client.post(
            "/api/auth/signup",
            json={"email": email, "password": password, "name": name},
        )
        self.assertEqual(r.status_code, 201, r.text)
        data = r.json()
        self.assertIn("token", data)
        self.assertEqual(data["user"]["role"], "fan")

        r2 = self.client.post(
            "/api/auth/login", json={"email": email, "password": password}
        )
        self.assertEqual(r2.status_code, 200)
        return r2.json()["token"]

    def _admin_token(self):
        r = self.client.post(
            "/api/auth/login",
            json={"email": config.ADMIN_EMAIL, "password": config.ADMIN_PASSWORD},
        )
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["token"]

    def test_01_health_and_matches(self):
        r = self.client.get("/api/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"status": "ok"})

        m = self.client.get("/api/matches")
        self.assertEqual(m.status_code, 200)
        ids = [x["match_id"] for x in m.json()["matches"]]
        self.assertIn("demo", ids)

    def test_02_auth_roles_and_admin_simulate(self):
        fan_tok = self._signup_and_login("fan1@test.com", "Secret123", "Aarav")
        admin_tok = self._admin_token()

        # Unauthenticated -> 401
        r_unauth = self.client.post("/api/matches/demo/simulate")
        self.assertEqual(r_unauth.status_code, 401)

        # Fan -> 403
        r_fan = self.client.post(
            "/api/matches/demo/simulate",
            headers={"Authorization": f"Bearer {fan_tok}"},
        )
        self.assertEqual(r_fan.status_code, 403)

        # Admin -> 200
        r_admin = self.client.post(
            "/api/matches/demo/simulate",
            json={"outcome": "4"},
            headers={"Authorization": f"Bearer {admin_tok}"},
        )
        self.assertEqual(r_admin.status_code, 200, r_admin.text)
        self.assertEqual(r_admin.json()["ball"]["runs_off_bat"], 4)

    def test_03_predictions_lock_score_and_no_doubles(self):
        fan_tok = self._signup_and_login("predfan@test.com", "Secret123", "Priya")
        admin_tok = self._admin_token()
        fan_h = {"Authorization": f"Bearer {fan_tok}"}
        admin_h = {"Authorization": f"Bearer {admin_tok}"}

        # Over 1 already started in test_02 -> must reject (409)
        r_locked = self.client.post(
            "/api/matches/demo/predictions",
            json={"innings": 1, "over": 1, "bucket": "0-5"},
            headers=fan_h,
        )
        self.assertEqual(r_locked.status_code, 409)

        # Predict Over 2 (not started yet) -> 201
        r_ok = self.client.post(
            "/api/matches/demo/predictions",
            json={"innings": 1, "over": 2, "bucket": "11+"},
            headers=fan_h,
        )
        self.assertEqual(r_ok.status_code, 201)

        # Duplicate prediction for same over -> 409
        r_dup = self.client.post(
            "/api/matches/demo/predictions",
            json={"innings": 1, "over": 2, "bucket": "6-10"},
            headers=fan_h,
        )
        self.assertEqual(r_dup.status_code, 409)

        # Finish over 1 (5 more legal balls; test_02 bowled 1 legal ball)
        for _ in range(5):
            self.client.post("/api/matches/demo/simulate", json={"outcome": "1"}, headers=admin_h)

        # Bowl 6 legal balls of over 2 with 2 runs each = 12 runs (bucket 11+ -> 10 pts!)
        for _ in range(6):
            self.client.post("/api/matches/demo/simulate", json={"outcome": "2"}, headers=admin_h)

        lb = self.client.get("/api/matches/demo/leaderboard").json()["leaderboard"]
        priya = [row for row in lb if row["name"] == "Priya"]
        self.assertEqual(len(priya), 1)
        self.assertEqual(priya[0]["points"], 10)
        self.assertEqual(priya[0]["exact_hits"], 1)

    def test_04_chat_rate_limit_and_moderation(self):
        tok = self._signup_and_login("chatfan@test.com", "Secret123", "Rohan")
        headers = {"Authorization": f"Bearer {tok}"}

        # Moderation blocks abuse with HTTP 422
        r_bad = self.client.post(
            "/api/matches/demo/chat",
            json={"text": "You are such a fucking idiot"},
            headers=headers,
        )
        self.assertEqual(r_bad.status_code, 422)

        # 5 valid messages succeed, 6th within 10s returns HTTP 429
        for i in range(5):
            r = self.client.post(
                "/api/matches/demo/chat",
                json={"text": f"Go India! cheer {i}"},
                headers=headers,
            )
            self.assertEqual(r.status_code, 201, r.text)

        r_limit = self.client.post(
            "/api/matches/demo/chat",
            json={"text": "One too many"},
            headers=headers,
        )
        self.assertEqual(r_limit.status_code, 429)

    def test_05_ask_grounded_and_refusal(self):
        r_top = self.client.post(
            "/api/matches/demo/ask", json={"question": "Who is the top scorer?"}
        )
        self.assertEqual(r_top.status_code, 200)
        self.assertIn("runs", r_top.json()["answer"].lower())

        r_refuse = self.client.post(
            "/api/matches/demo/ask", json={"question": "What is the weather tomorrow?"}
        )
        self.assertEqual(r_refuse.status_code, 200)
        self.assertIn("don't have that data", r_refuse.json()["answer"].lower())

    def test_06_replay_and_50_ws_clients_under_1s(self):
        admin_tok = self._admin_token()
        headers = {"Authorization": f"Bearer {admin_tok}"}

        # Verify HTTP replay endpoint
        all_balls = self.client.get("/api/matches/demo/balls?since=0").json()["balls"]
        self.assertGreaterEqual(len(all_balls), 10)
        cutoff = all_balls[-4]["seq"]
        missed = self.client.get(f"/api/matches/demo/balls?since={cutoff}").json()["balls"]
        self.assertEqual([b["seq"] for b in missed], [b["seq"] for b in all_balls if b["seq"] > cutoff])

        async def run_ws_tests():
            # A. Reconnect replay delivers every missed ball strictly in order
            async with websockets.connect(f"{self.ws_url}&since={cutoff}") as ws:
                replayed = []
                for _ in range(len(missed)):
                    msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                    if msg.get("type") == "ball":
                        replayed.append(msg["seq"])
                self.assertEqual(replayed, [b["seq"] for b in missed])

            # B. 50 concurrent WebSocket clients receive a live ball within 1.0 second
            latest = all_balls[-1]["seq"]
            clients = []
            for _ in range(50):
                ws = await websockets.connect(f"{self.ws_url}&since={latest}")
                clients.append(ws)

            try:
                t0 = time.perf_counter()
                async with httpx.AsyncClient(base_url=self.base_url, timeout=5.0) as ac:
                    resp = await ac.post(
                        "/api/matches/demo/simulate",
                        json={"outcome": "6"},
                        headers=headers,
                    )
                    self.assertEqual(resp.status_code, 200)
                    expected_seq = resp.json()["ball"]["seq"]

                async def wait_for_ball(ws):
                    deadline = time.perf_counter() + 1.0
                    while time.perf_counter() < deadline:
                        rem = max(0.05, deadline - time.perf_counter())
                        raw = await asyncio.wait_for(ws.recv(), timeout=rem)
                        msg = json.loads(raw)
                        if msg.get("type") == "ball" and msg.get("seq") == expected_seq:
                            return time.perf_counter() - t0
                    raise AssertionError("Ball not received within 1s")

                latencies = await asyncio.gather(*(wait_for_ball(c) for c in clients))
                self.assertEqual(len(latencies), 50)
                self.assertLess(max(latencies), 1.0, f"Slowest client took {max(latencies):.3f}s")
            finally:
                await asyncio.gather(*(c.close() for c in clients))

        asyncio.run(run_ws_tests())


if __name__ == "__main__":
    unittest.main(verbosity=2)
