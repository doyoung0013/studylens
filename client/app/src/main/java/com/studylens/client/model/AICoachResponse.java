package com.studylens.client.model;

import com.google.gson.annotations.SerializedName;

import java.util.List;

/** GET·POST /api/study/report/ai/ — 생성형 AI 학습 코치 결과 */
public class AICoachResponse {
    public boolean cached;
    public String period;
    public String start;
    public String end;

    @SerializedName("created_at")
    public String createdAt;

    public Coaching coaching;

    public static class Coaching {
        public String summary;
        public List<Pattern> patterns;
        public List<Suggestion> suggestions;
        public String encouragement;
    }

    public static class Pattern {
        public String title;
        public String evidence;
    }

    public static class Suggestion {
        public String title;
        public String action;
        public String reason;
    }

    /** POST 요청 바디 */
    public static class Request {
        String period;

        public Request(String period) {
            this.period = period;
        }
    }
}
