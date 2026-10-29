/* =====================================================
   DIET PLAN AI SERVICE — seven-day plan API functions
   -----------------------------------------------------
   Mirrors the pattern of dietAiService.js: every call to
   the Python seven-day plan service goes through here so
   no route ever touches the service URL directly.

   This is a SECOND Python service, separate from the one
   used by /api/diet/predict:

     AI Service/diet            :5051  -> /predict-diet
     AI Service/diet_plan_service :5052 -> /predict-plan

   Python service endpoint:
     POST /predict-plan
       -> { patient, model_prediction, plan, warnings, ... }

   Nothing here writes to the database.
   ===================================================== */

const { URL } = require("url");

const DIET_PLAN_AI_URL = process.env.DIET_PLAN_AI_URL || "http://127.0.0.1:5052";

const _rawTimeout = Number(process.env.DIET_PLAN_TIMEOUT_MS || 30000);
const DIET_PLAN_TIMEOUT_MS =
    Number.isFinite(_rawTimeout) && _rawTimeout > 0 ? _rawTimeout : 30000;

/* Guard against SSRF: only allow requests to loopback addresses */
const _allowedHosts = new Set(["localhost", "127.0.0.1", "::1"]);
function _validateDietPlanUrl(base) {
    const parsed = new URL(base);
    if (!_allowedHosts.has(parsed.hostname))
        throw new DietPlanServiceError(
            `DIET_PLAN_AI_URL hostname '${parsed.hostname}' is not allowed.`,
            502
        );
}

/* Error type that carries the HTTP status the route should return */
class DietPlanServiceError extends Error {
    constructor(message, status = 502, details = [], missingFiles = null) {
        super(message);
        this.name = "DietPlanServiceError";
        this.status = status;
        this.details = Array.isArray(details) ? details : [details];
        this.missingFiles = missingFiles;
    }
}

/* =====================================================
   SEVEN-DAY PLAN  ->  POST /predict-plan
   Returns the full structured plan from the Python service.
   ===================================================== */
async function generatePlan(payload) {
    _validateDietPlanUrl(DIET_PLAN_AI_URL);

    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), DIET_PLAN_TIMEOUT_MS);

    let res;
    try {
        res = await fetch(`${DIET_PLAN_AI_URL}/predict-plan`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
            signal: controller.signal
        });
    } catch (err) {
        const timedOut = err && err.name === "AbortError";
        throw new DietPlanServiceError(
            timedOut
                ? "Diet plan AI service timed out."
                : "Diet plan AI service is unavailable.",
            502,
            [
                timedOut
                    ? `No response within ${DIET_PLAN_TIMEOUT_MS} ms.`
                    : err.message
            ]
        );
    } finally {
        clearTimeout(timer);
    }

    const data = await res.json().catch(() => null);

    if (!res.ok) {
        const details = Array.isArray(data && data.details) && data.details.length
            ? data.details
            : (data && data.message ? [data.message] : [`HTTP ${res.status}`]);

        /* 422 = the Python service rejected the input */
        if (res.status === 422)
            throw new DietPlanServiceError(
                (data && data.message) || "The diet plan service rejected the input.",
                422,
                details
            );

        /* 503 = models / catalogue missing or unusable */
        if (res.status === 503)
            throw new DietPlanServiceError(
                "Diet plan AI service is not ready. Required model or data files are missing.",
                503,
                details,
                (data && data.missing_files) || null
            );

        throw new DietPlanServiceError(
            "Diet plan AI service returned an error.",
            502,
            details
        );
    }

    if (!data || data.success !== true || !data.plan)
        throw new DietPlanServiceError(
            "Diet plan AI service returned an unexpected response.",
            502
        );

    return data;
}

module.exports = {
    generatePlan,
    DietPlanServiceError,
    DIET_PLAN_AI_URL
};
