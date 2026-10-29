"""
Standalone NALAM AI diet recommendation + seven-day meal plan service.

This process is intentionally separate from the Node.js backend:

    * It never imports Node code, never connects to PostgreSQL and never
      writes to the clinical record.
    * It loads the existing trained models in read-only mode.
    * It can be run on its own for testing.

Run it from the project root:

    python "AI Service/diet_plan_service/app.py"

The Node backend can later call POST http://127.0.0.1:5052/predict-plan, but
nothing in the existing backend is modified by this service.
"""

from __future__ import annotations

import logging
import sys
from typing import Any, Dict

from flask import Flask, Response, jsonify, request

from config import HOST, MAX_REQUEST_BYTES, PORT, SERVICE_NAME, SERVICE_VERSION
from engine import AssetError, DietPlanService, InputError, PlanError

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger("diet_plan_service")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_REQUEST_BYTES
app.config["JSON_SORT_KEYS"] = False

SERVICE = DietPlanService()


def _error(code: str, message: str, status: int, **extra: Any) -> Response:
    body: Dict[str, Any] = {
        "success": False,
        "error": code,
        "message": message,
    }
    body.update(extra)
    return jsonify(body), status


@app.get("/")
def index():
    return jsonify(
        {
            "service": SERVICE_NAME,
            "version": SERVICE_VERSION,
            "status": SERVICE.health()["status"],
            "endpoints": [
                "GET  /health",
                "GET  /foods",
                "GET  /food-info?name=Oats",
                "POST /predict-plan",
                "POST /predict-plan?format=csv",
            ],
        }
    )


@app.get("/health")
def health():
    return jsonify(SERVICE.health())


@app.get("/foods")
def foods():
    try:
        catalogue = SERVICE.catalogue()
    except AssetError as exc:
        return _error(
            "MISSING_ASSETS",
            "Required model or data files are missing.",
            503,
            missing_files=exc.missing,
        )

    category = request.args.get("category")
    if category:
        catalogue = [
            food
            for food in catalogue
            if food["category"].lower() == category.strip().lower()
        ]

    return jsonify(
        {
            "success": True,
            "count": len(catalogue),
            "foods": catalogue,
            "nutrition_basis": "per 100 g",
        }
    )


@app.get("/food-info")
def food_info():
    name = request.args.get("name")
    if not name:
        return _error(
            "MISSING_QUERY",
            "Query parameter 'name' is required.",
            422,
        )

    try:
        food = SERVICE.food_info(name)
    except AssetError as exc:
        return _error(
            "MISSING_ASSETS",
            "Required model or data files are missing.",
            503,
            missing_files=exc.missing,
        )

    if food is None:
        return jsonify(
            {
                "success": True,
                "found": False,
                "food": None,
                "message": f"No catalogue entry matched '{name}'.",
            }
        )

    return jsonify({"success": True, "found": True, "food": food})


@app.post("/predict-plan")
def predict_plan():
    if not request.is_json:
        return _error(
            "UNSUPPORTED_MEDIA_TYPE",
            "Content-Type must be application/json.",
            415,
        )

    payload = request.get_json(silent=True)
    if payload is None:
        return _error(
            "INVALID_JSON",
            "Request body must contain valid JSON.",
            400,
        )

    try:
        result = SERVICE.predict_plan(payload)
    except AssetError as exc:
        logger.error("Plan request rejected: missing assets.")
        return _error(
            "MISSING_ASSETS",
            "Required model or data files are missing or unusable.",
            503,
            missing_files=exc.missing,
        )
    except InputError as exc:
        logger.info("Plan request rejected: %d validation error(s).", len(exc.errors))
        return _error(
            "INPUT_VALIDATION",
            "The request is missing required fields or contains invalid values.",
            422,
            details=exc.errors,
        )
    except PlanError as exc:
        logger.info("Plan request could not be generated: %s", exc)
        return _error(
            "PLAN_NOT_POSSIBLE",
            str(exc),
            422,
            details=exc.details,
        )
    except Exception:  # noqa: BLE001
        logger.exception("Unexpected error while generating a diet plan.")
        return _error(
            "INTERNAL_ERROR",
            "The diet plan could not be generated because of an internal error.",
            500,
        )

    if request.args.get("format", "").strip().lower() == "csv":
        csv_text = SERVICE.plan_to_csv(result)
        return Response(
            csv_text,
            mimetype="text/csv",
            headers={
                "Content-Disposition": (
                    'attachment; filename="generated_7_day_diet_plan.csv"'
                )
            },
        )

    return jsonify(result)


@app.errorhandler(413)
def payload_too_large(_error_obj):
    return _error(
        "PAYLOAD_TOO_LARGE",
        f"Request body exceeds {MAX_REQUEST_BYTES} bytes.",
        413,
    )


@app.errorhandler(404)
def not_found(_error_obj):
    return _error("NOT_FOUND", "Endpoint not found.", 404)


@app.errorhandler(405)
def method_not_allowed(_error_obj):
    return _error("METHOD_NOT_ALLOWED", "Method not allowed.", 405)


if __name__ == "__main__":
    status = SERVICE.health()
    logger.info("Starting %s v%s on http://%s:%s", SERVICE_NAME, SERVICE_VERSION, HOST, PORT)
    if status["missing_or_invalid"]:
        logger.error(
            "Service is degraded. Fix these assets before calling /predict-plan:"
        )
        for item in status["missing_or_invalid"]:
            logger.error("  - %s: %s (%s)", item["name"], item["path"], item["error"])
    else:
        logger.info(
            "All models and the food catalogue are loaded. %d foods available.",
            status["data"]["food_catalogue"]["foods"],
        )
    app.run(host=HOST, port=PORT, debug=False, threaded=True)
