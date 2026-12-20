import json
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework.throttling import ScopedRateThrottle

from . import ai_coach
from .models import AICoachReport, DistractionInterval, StudySession
from .reports import build_report

PW = "Study-pass-2026!"
GOOD = {
    "summary": "저녁 시간대 집중도가 높아요.",
    "patterns": [{"title": "저녁 집중", "evidence": "21시 순공부 비율 90%"}],
    "suggestions": [
        {"title": "저녁 공부 늘리기", "action": "21시에 30분 더", "reason": "21시 집중도 최고"},
        {"title": "휴대폰 멀리", "action": "책상 밖에 두기", "reason": "휴대폰 1시간당 2회"},
        {"title": "목표 조정", "action": "목표 50분", "reason": "달성 2/7일"},
        {"title": "초과 항목", "action": "잘려야 함", "reason": "-"},
    ],
    "encouragement": "꾸준함이 가장 큰 무기예요!",
}


class FakeMessages:
    def __init__(self, payload=GOOD, stop_reason="end_turn"):
        self.calls = []
        self.payload = payload
        self.stop_reason = stop_reason

    def create(self, **kwargs):
        self.calls.append(kwargs)
        text = self.payload if isinstance(self.payload, str) else json.dumps(self.payload, ensure_ascii=False)
        return SimpleNamespace(
            stop_reason=self.stop_reason,
            content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)],
        )


def fake_client(messages):
    return SimpleNamespace(beta=SimpleNamespace(messages=messages))


@override_settings(STUDYLENS_AI_MODEL="test-model", STUDYLENS_AI_FALLBACKS=True, STUDYLENS_AI_EFFORT="medium")
class AICoachTest(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("coach_user", email="me@example.com", password=PW)
        self.api = APIClient()
        self.api.force_authenticate(self.user)
        self.study(50, phone=5)
        self.fake = FakeMessages()
        patcher = mock.patch.object(ai_coach, "get_client", return_value=fake_client(self.fake))
        patcher.start()
        self.addCleanup(patcher.stop)

    def study(self, minutes, phone=0, ago=2):
        start = timezone.now() - timedelta(hours=ago)
        s = StudySession.objects.create(user=self.user, start_time=start, end_time=start + timedelta(minutes=minutes))
        if phone:
            DistractionInterval.objects.create(session=s, start_time=start + timedelta(minutes=10),
                                               end_time=start + timedelta(minutes=10 + phone))

    def test_ai_input_has_only_aggregates(self):
        today = timezone.localdate()
        report = build_report(self.user, "week", today - timedelta(days=6), today)
        data = ai_coach.build_ai_input(report)
        raw = json.dumps(data, ensure_ascii=False)
        for secret in ("coach_user", "me@example.com", "image_url", "captured_at", "username"):
            self.assertNotIn(secret, raw)
        self.assertEqual(data["totals"]["study_minutes"], 50.0)
        self.assertEqual(data["totals"]["distracted_minutes"], 5.0)
        self.assertTrue(all(h["study_minutes"] > 0 for h in data["hourly"]))  # 공부한 시간대만
        self.assertEqual(len(data["daily"]), 7)
        self.assertIn(data["daily"][0]["weekday"], ai_coach.WEEKDAYS)

    def test_generate_then_cached(self):
        res = self.api.post("/api/study/report/ai/", {"period": "week"}, format="json")
        self.assertEqual(res.status_code, 201)
        self.assertFalse(res.data["cached"])
        self.assertEqual(res.data["coaching"]["summary"], GOOD["summary"])
        self.assertEqual(len(res.data["coaching"]["suggestions"]), 3)  # 최대 3개로 자름

        call = self.fake.calls[0]
        self.assertEqual(call["model"], "test-model")
        self.assertEqual(call["output_config"]["format"]["type"], "json_schema")
        self.assertEqual(call["output_config"]["effort"], "medium")
        self.assertEqual(call["fallbacks"], "default")
        self.assertNotIn("thinking", call)
        self.assertNotIn("coach_user", call["messages"][0]["content"])

        # 같은 집계 → 저장된 결과, AI 재호출 없음
        res = self.api.post("/api/study/report/ai/", {"period": "week"}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.data["cached"])
        self.assertEqual(len(self.fake.calls), 1)

        # 새 공부 기록 → 집계가 바뀌어 다시 분석
        self.study(30, ago=1)
        res = self.api.post("/api/study/report/ai/", {"period": "week"}, format="json")
        self.assertEqual(res.status_code, 201)
        self.assertEqual(len(self.fake.calls), 2)

    def test_get_latest(self):
        self.assertEqual(self.api.get("/api/study/report/ai/?period=week").status_code, 404)
        self.api.post("/api/study/report/ai/", {"period": "week"}, format="json")
        res = self.api.get("/api/study/report/ai/?period=week")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["coaching"]["encouragement"], GOOD["encouragement"])

    def test_no_data_does_not_call_ai(self):
        StudySession.objects.all().delete()
        res = self.api.post("/api/study/report/ai/", {"period": "week"}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(self.fake.calls, [])

    @override_settings(STUDYLENS_AI_MODEL="")
    def test_disabled_returns_503(self):
        res = self.api.post("/api/study/report/ai/", {"period": "week"}, format="json")
        self.assertEqual(res.status_code, 503)
        self.assertEqual(self.fake.calls, [])

    def test_refusal_and_bad_json(self):
        self.fake.stop_reason = "refusal"
        res = self.api.post("/api/study/report/ai/", {"period": "week"}, format="json")
        self.assertEqual(res.status_code, 502)
        self.assertFalse(AICoachReport.objects.exists())

        self.fake.stop_reason = "end_turn"
        self.fake.payload = "not json"
        res = self.api.post("/api/study/report/ai/", {"period": "week"}, format="json")
        self.assertEqual(res.status_code, 502)

        self.fake.payload = {"summary": "필드 누락"}
        res = self.api.post("/api/study/report/ai/", {"period": "week"}, format="json")
        self.assertEqual(res.status_code, 502)

    @override_settings(STUDYLENS_AI_FALLBACKS=False)
    def test_fallbacks_can_be_disabled(self):
        self.api.post("/api/study/report/ai/", {"period": "week"}, format="json")
        self.assertNotIn("fallbacks", self.fake.calls[0])
        self.assertNotIn("betas", self.fake.calls[0])

    def test_rate_limit_only_on_new_generation(self):
        rates = {"signup": "10/hour", "friend_request": "60/hour", "group_join": "30/hour", "ai_coach": "1/day"}
        with mock.patch.object(ScopedRateThrottle, "THROTTLE_RATES", rates):
            self.assertEqual(self.api.post("/api/study/report/ai/", {"period": "week"}, format="json").status_code, 201)
            # 저장된 결과는 제한에 걸리지 않음
            self.assertEqual(self.api.post("/api/study/report/ai/", {"period": "week"}, format="json").status_code, 200)
            # 새로 생성해야 하면 제한
            self.study(20, ago=1)
            self.assertEqual(self.api.post("/api/study/report/ai/", {"period": "week"}, format="json").status_code, 429)

    def test_invalid_period(self):
        self.assertEqual(self.api.post("/api/study/report/ai/", {"period": "year"}, format="json").status_code, 400)

    def test_requires_auth(self):
        self.assertEqual(APIClient().post("/api/study/report/ai/", {}, format="json").status_code, 401)
