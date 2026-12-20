"""
생성형 AI 학습 코치.

리포트(reports.build_report)의 집계값만 AI에 보내 학습 패턴 분석과 개선 방안을 받는다.
- 보내는 것: 시간·횟수·비율 같은 숫자 집계 (아이디·이메일·사진·친구 정보는 보내지 않음)
- 응답은 JSON 스키마로 고정해 앱에서 그대로 표시
- 같은 집계로 다시 요청하면 저장된 결과를 재사용 (비용 절감)

설정 (settings / 환경변수)
- STUDYLENS_AI_MODEL : 사용할 모델 ID. 비어 있으면 AI 기능 비활성화
- ANTHROPIC_API_KEY   : API 키 (SDK가 환경변수에서 읽음)
"""
import hashlib
import json
import logging

from django.conf import settings

log = logging.getLogger(__name__)

WEEKDAYS = ["월", "화", "수", "목", "금", "토", "일"]


class AICoachUnavailable(Exception):
    """AI 기능을 쓸 수 없는 설정 상태 (모델·키·SDK 없음)."""


class AICoachError(Exception):
    """AI 호출은 했지만 결과를 만들지 못함 (네트워크, 거절, 형식 오류 등)."""


SYSTEM_PROMPT = """당신은 학생의 공부 습관을 데이터로 분석해 주는 학습 코치입니다.
입력은 웹캠으로 측정한 한 사람의 공부 기록 집계입니다.
- 순공부: 공부 시간에서 휴대폰 사용(딴짓)과 자리 이탈 시간을 뺀 시간
- focus_rate: 순공부 ÷ 전체 공부 시간 × 100 (%)
- focus_streaks: 딴짓·자리 이탈 없이 이어진 순공부 구간 (1분 미만 제외)
- deep_focus: 그중 25분 이상 이어진 구간
- away / phone: 자리 이탈과 휴대폰 사용 횟수와 시간, per_hour는 공부 1시간당 횟수

작성 원칙
- 입력에 있는 숫자만 근거로 삼고, 없는 사실을 지어내지 마세요.
- 패턴마다 근거가 되는 숫자를 함께 적으세요. (예: "21시 순공부 비율 92%로 가장 높음")
- 개선 방안은 내일 바로 해 볼 수 있을 만큼 구체적으로 쓰세요. (시간대, 분량, 방법)
- 공부한 날이 3일 미만이면 데이터가 적어 판단이 이르다는 점을 요약에 밝히세요.
- 기간의 마지막 날은 아직 진행 중일 수 있습니다.
- 한국어 해요체로, 짧고 따뜻하게 쓰세요. 꾸짖지 마세요.
- 의학적·심리적 진단은 하지 마세요."""

OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string", "description": "학습 패턴 전체 요약 2~3문장"},
        "patterns": {
            "type": "array",
            "description": "데이터에서 발견한 패턴 2~4개",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "evidence": {"type": "string", "description": "근거가 되는 숫자"},
                },
                "required": ["title", "evidence"],
                "additionalProperties": False,
            },
        },
        "suggestions": {
            "type": "array",
            "description": "구체적인 개선 방안 3개",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "action": {"type": "string", "description": "바로 실천할 행동"},
                    "reason": {"type": "string", "description": "이 방안을 제안한 데이터 근거"},
                },
                "required": ["title", "action", "reason"],
                "additionalProperties": False,
            },
        },
        "encouragement": {"type": "string", "description": "응원 한 문장"},
    },
    "required": ["summary", "patterns", "suggestions", "encouragement"],
    "additionalProperties": False,
}


# ------------------------------------------------------------------
# 입력 만들기
# ------------------------------------------------------------------
def _m(seconds):
    return round(seconds / 60, 1)


def build_ai_input(report):
    """리포트에서 AI에 보낼 숫자 집계만 추린다. 개인 식별 정보는 포함하지 않는다."""
    from datetime import date

    t, g = report["totals"], report["goal"]
    return {
        "period": {"start": report["start"], "end": report["end"], "days": g["days"]},
        "daily_goal_minutes": g["daily_goal_minutes"],
        "totals": {
            "study_minutes": _m(t["total_seconds"]),
            "focus_minutes": _m(t["focus_seconds"]),
            "distracted_minutes": _m(t["distracted_seconds"]),
            "focus_rate": t["focus_rate"],
            "study_days": t["study_days"],
            "avg_focus_minutes_per_study_day": _m(t["avg_focus_seconds_per_study_day"]),
        },
        "goal": {"achieved_days": g["achieved_days"], "days": g["days"]},
        "hourly": [
            {
                "hour": h["hour"],
                "study_minutes": _m(h["total_seconds"]),
                "focus_minutes": _m(h["focus_seconds"]),
                "focus_rate": h["focus_rate"],
            }
            for h in report["hourly"]
            if h["total_seconds"] > 0
        ],
        "best_time_band": report["best_time_band"]["label"] if report["best_time_band"] else None,
        "focus_streaks": {
            "count": report["focus_streaks"]["count"],
            "avg_minutes": _m(report["focus_streaks"]["avg_seconds"]),
            "longest_minutes": _m(report["focus_streaks"]["longest_seconds"]),
        },
        "deep_focus": {
            "threshold_minutes": report["deep_focus"]["threshold_minutes"],
            "count": report["deep_focus"]["count"],
            "total_minutes": _m(report["deep_focus"]["total_seconds"]),
        },
        "away": {
            "count": report["away"]["count"],
            "total_minutes": _m(report["away"]["total_seconds"]),
            "per_hour": report["away"]["per_hour"],
        },
        "phone": {
            "count": report["phone"]["count"],
            "total_minutes": _m(report["phone"]["total_seconds"]),
            "per_hour": report["phone"]["per_hour"],
        },
        "previous_period": {
            "focus_minutes": _m(report["comparison"]["previous_focus_seconds"]),
            "change_rate": report["comparison"]["change_rate"],
        },
        "streak_days": report["streak"]["current_days"],
        "daily": [
            {
                "date": d["date"],
                "weekday": WEEKDAYS[date.fromisoformat(d["date"]).weekday()],
                "study_minutes": _m(d["total_seconds"]),
                "focus_minutes": _m(d["focus_seconds"]),
                "goal_achieved": d["goal_achieved"],
                "away_count": d.get("away_count", 0),
                "phone_count": d.get("phone_count", 0),
            }
            for d in report["daily"]
        ],
    }


def input_hash(data):
    """같은 집계인지 판별하는 지문 (모델이 바뀌면 다른 결과로 취급)."""
    raw = json.dumps({"model": settings.STUDYLENS_AI_MODEL, "data": data}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------
# AI 호출
# ------------------------------------------------------------------
def is_enabled():
    return bool(settings.STUDYLENS_AI_MODEL)


def get_client():
    if not is_enabled():
        raise AICoachUnavailable("AI 리포트가 설정되지 않았습니다. (STUDYLENS_AI_MODEL)")
    try:
        import anthropic
    except ImportError:
        raise AICoachUnavailable("AI SDK가 설치되지 않았습니다. (pip install anthropic)")
    return anthropic.Anthropic(timeout=settings.STUDYLENS_AI_TIMEOUT_SEC)


def _validate(result):
    if not isinstance(result, dict):
        raise AICoachError("AI 응답 형식이 올바르지 않습니다.")
    for key in ("summary", "patterns", "suggestions", "encouragement"):
        if key not in result:
            raise AICoachError("AI 응답 형식이 올바르지 않습니다.")
    result["patterns"] = [p for p in result["patterns"] if isinstance(p, dict)][:4]
    result["suggestions"] = [s for s in result["suggestions"] if isinstance(s, dict)][:3]
    return result


def generate_coaching(data, client=None):
    """집계 데이터를 AI에 보내 {summary, patterns, suggestions, encouragement} 를 받는다."""
    import anthropic

    client = client or get_client()
    request = {
        "model": settings.STUDYLENS_AI_MODEL,
        "max_tokens": 16000,
        "system": SYSTEM_PROMPT,
        "output_config": {
            "effort": settings.STUDYLENS_AI_EFFORT,
            "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA},
        },
        "messages": [{
            "role": "user",
            "content": "다음 공부 기록 집계를 분석해 학습 패턴과 개선 방안을 알려 주세요.\n\n"
                       + json.dumps(data, ensure_ascii=False, indent=1),
        }],
    }
    if settings.STUDYLENS_AI_FALLBACKS:
        # 모델이 요청을 거절하면 서버가 다른 모델로 같은 요청을 다시 처리
        request["betas"] = ["server-side-fallback-2026-07-01"]
        request["fallbacks"] = "default"

    try:
        response = client.beta.messages.create(**request)
    except anthropic.AuthenticationError:
        log.error("AI 인증 실패: API 키를 확인하세요")
        raise AICoachUnavailable("AI 리포트 설정에 문제가 있습니다. 관리자에게 문의해 주세요.")
    except anthropic.RateLimitError:
        raise AICoachError("AI 요청이 많아 잠시 후 다시 시도해 주세요.")
    except anthropic.APIStatusError as e:
        log.warning("AI 호출 실패: %s %s", e.status_code, getattr(e, "message", ""))
        raise AICoachError("AI 분석 중 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.")
    except anthropic.APIConnectionError:
        raise AICoachError("AI 서버에 연결할 수 없습니다. 잠시 후 다시 시도해 주세요.")

    if response.stop_reason == "refusal":
        raise AICoachError("AI가 이 요청에 대한 분석을 제공하지 않았습니다.")
    if response.stop_reason == "max_tokens":
        raise AICoachError("AI 응답이 너무 길어 중단되었습니다. 다시 시도해 주세요.")

    text = next((b.text for b in response.content if getattr(b, "type", None) == "text"), None)
    try:
        result = json.loads(text) if text else None
    except (TypeError, ValueError):
        result = None
    if result is None:
        raise AICoachError("AI 응답을 해석하지 못했습니다. 다시 시도해 주세요.")
    return _validate(result)
