"""
Meal plan engine for the standalone NALAM AI diet service.

Pipeline (no training, no database access):

    1. Load the four existing model files read-only.
    2. Load food_data.csv and the optional reference CSVs.
    3. Build the 31-feature row expected by the existing AI Service models and
       ask them for the diet type, the food and the meal type.
    4. Score every allowed catalogue food with the 21-feature per-food
       suitability model.
    5. Apply diet-preference, allergy and clinical safety rules.
    6. Choose foods for five daily slots across seven days, with variety.
    7. Size portions against the patient's daily calorie target and return
       structured JSON (optionally CSV).

Every numeric nutrition value in food_data.csv is treated as "per 100 g".
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import math
import platform
import random
import re
import warnings
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import joblib
import numpy as np
import pandas as pd

from config import (
    ALLERGY_TAG_SYNONYMS,
    ANIMAL_TAGS,
    BREAKFAST_PROTEIN_PREFERRED,
    CALORIE_FACTOR,
    CATEGORICAL_FEATURES_31,
    CATEGORY_TO_ROLE,
    DAY_NAMES,
    DIET_MODEL_PATH,
    ENVIRONMENT_DATA_PATH,
    ENVIRONMENT_DEFAULTS,
    ENUMS,
    EXERCISE_BY_ACTIVITY,
    FOOD_DATA_COLUMNS,
    FOOD_DATA_PATH,
    FOOD_LABELS_PATH,
    FOOD_MODEL_PATH,
    FOOD_NUMERIC_COLUMNS,
    FOOD_TAGS,
    JUNK_FOOD_IDS,
    LAB_DEFAULTS,
    LIFESTYLE_DEFAULTS,
    LOW_CARB_MAX_G,
    LOW_SODIUM_MAX_MG,
    LOW_SUGAR_MAX_G,
    MAX_SERVING_G,
    MEAL_MODEL_PATH,
    MEDICAL_HISTORY_PATTERNS,
    MIN_SERVING_G,
    MODEL_KEYS,
    NUMERIC_FEATURES_31,
    NUMERIC_LIMITS,
    OPTIONAL_DEFAULTS_31,
    PATIENT_DATA_PATH,
    REQUIRED_INPUTS,
    REQUIRED_ROLES,
    ROLE_WEIGHTS,
    SERVICE_NAME,
    SERVICE_VERSION,
    SERVING_STEP_G,
    SLOT_CALORIE_SHARE,
    SLOT_LABELS,
    SLOT_TEMPLATE,
    SLOTS,
    SUITABILITY_ALLERGY_ORDER,
    SUITABILITY_FEATURES,
    SUITABILITY_MODEL_CANDIDATES,
    SYMPTOM_PATTERNS,
    VALUE_ALIASES,
    VEGETARIAN_BLOCKED_TAGS,
    YES_NO_INPUTS,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class AssetError(RuntimeError):
    """A required model or data file is missing or unusable."""

    def __init__(self, missing: Sequence[Dict[str, Any]]):
        self.missing = list(missing)
        super().__init__("Required model or data files are missing or unusable.")


class InputError(ValueError):
    """The request payload is incomplete or invalid."""

    def __init__(self, errors: Sequence[str]):
        self.errors = list(errors)
        super().__init__("Input validation failed.")


class PlanError(RuntimeError):
    """A plan cannot be produced from the supplied inputs and catalogue."""

    def __init__(self, message: str, details: Optional[Sequence[str]] = None):
        self.details = list(details or [])
        super().__init__(message)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _blank(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str) and not value.strip():
        return True
    if isinstance(value, float) and math.isnan(value):
        return True
    return False


def _native(value: Any) -> Any:
    """Convert numpy / pandas scalars to plain JSON-safe Python values."""
    if value is None:
        return None
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        value = float(value)
    if isinstance(value, float) and math.isnan(value):
        return None
    if isinstance(value, (np.bool_,)):
        return bool(value)
    if isinstance(value, np.ndarray):
        return value.tolist()
    return value


def _text(value: Any, default: str = "") -> str:
    if _blank(value):
        return default
    return str(value).strip()


def _clamp_grams(grams: float) -> int:
    grams = max(MIN_SERVING_G, min(MAX_SERVING_G, grams))
    stepped = int(round(grams / SERVING_STEP_G)) * SERVING_STEP_G
    return max(MIN_SERVING_G, min(MAX_SERVING_G, stepped))


def _nutrition(food: Dict[str, Any], serving_g: int) -> Dict[str, Any]:
    factor = serving_g / 100.0
    return {
        "calories": round(food["calories"] * factor),
        "protein_g": round(food["protein"] * factor, 1),
        "carbs_g": round(food["carbs"] * factor, 1),
        "fat_g": round(food["fat"] * factor, 1),
        "fiber_g": round(food["fiber"] * factor, 1),
        "sugar_g": round(food["sugar"] * factor, 1),
        "sodium_mg": round(food["sodium"] * factor),
    }


def _sum_nutrition(items: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    totals = {
        "calories": 0.0,
        "protein_g": 0.0,
        "carbs_g": 0.0,
        "fat_g": 0.0,
        "fiber_g": 0.0,
        "sugar_g": 0.0,
        "sodium_mg": 0.0,
    }
    for item in items:
        for key in totals:
            totals[key] += float(item.get(key, 0) or 0)
    return {
        "calories": round(totals["calories"]),
        "protein_g": round(totals["protein_g"], 1),
        "carbs_g": round(totals["carbs_g"], 1),
        "fat_g": round(totals["fat_g"], 1),
        "fiber_g": round(totals["fiber_g"], 1),
        "sugar_g": round(totals["sugar_g"], 1),
        "sodium_mg": round(totals["sodium_mg"]),
    }
# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class DietPlanService:
    """Loads the existing models once and serves seven-day plans."""

    def __init__(self) -> None:
        self.models: Dict[str, Any] = {}
        self.model_paths: Dict[str, str] = {}
        self.asset_errors: List[Dict[str, Any]] = []
        self.load_warnings: List[str] = []
        self.trained_sklearn_versions: Set[str] = set()

        self.foods: List[Dict[str, Any]] = []
        self.food_by_id: Dict[str, Dict[str, Any]] = {}
        self.patient_df: Optional[pd.DataFrame] = None
        self.environment_df: Optional[pd.DataFrame] = None
        self.food_labels_available = False

        self._load_assets()

    # -- loading -----------------------------------------------------------

    def _load_assets(self) -> None:
        self._load_model("diet", "diet_type_model", DIET_MODEL_PATH)
        self._load_model("food", "food_model", FOOD_MODEL_PATH)
        self._load_model("meal", "meal_type_model", MEAL_MODEL_PATH)

        suitability_path = next(
            (p for p in SUITABILITY_MODEL_CANDIDATES if p.exists()),
            SUITABILITY_MODEL_CANDIDATES[0],
        )
        self._load_model("suitability", "food_suitability_model", suitability_path)
        self._validate_suitability_model(suitability_path)

        self._load_food_catalogue()
        self.patient_df = self._load_reference(
            PATIENT_DATA_PATH, "patient_data.csv"
        )
        self.environment_df = self._load_reference(
            ENVIRONMENT_DATA_PATH, "environment_data.csv"
        )
        self.food_labels_available = FOOD_LABELS_PATH.exists()
        if not self.food_labels_available:
            self.load_warnings.append(
                f"Reference labels not found: {FOOD_LABELS_PATH}. "
                "They are only needed for training, so plans are unaffected."
            )

        if self.asset_errors:
            logger.error(
                "Diet plan service started with %d missing/unusable asset(s).",
                len(self.asset_errors),
            )

    def _load_model(self, key: str, name: str, path) -> None:
        if not path.exists():
            self.asset_errors.append(
                {
                    "name": name,
                    "kind": "model",
                    "path": str(path),
                    "error": "File not found.",
                }
            )
            return

        try:
            # Capture (and hide) scikit-learn version drift warnings so the
            # service does not spam its log on every start.
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                model = joblib.load(path)

            if not hasattr(model, "predict"):
                raise ValueError(
                    "The file did not contain a scikit-learn estimator/pipeline."
                )

            self.models[key] = model
            self.model_paths[key] = str(path)

            for warning in caught:
                message = str(warning.message)
                if "Trying to unpickle" in message or "InconsistentVersion" in message:
                    match = re.search(r"from version ([\d.]+)", message)
                    if match:
                        self.trained_sklearn_versions.add(match.group(1))
        except Exception as exc:  # noqa: BLE001 - surfaced through /health
            self.asset_errors.append(
                {
                    "name": name,
                    "kind": "model",
                    "path": str(path),
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )

    def _validate_suitability_model(self, path) -> None:
        model = self.models.get("suitability")
        if model is None:
            return

        raw_features = getattr(model, "feature_names_in_", None)
        features = [] if raw_features is None else list(raw_features)
        missing = [f for f in SUITABILITY_FEATURES if f not in features]

        if missing:
            self.asset_errors.append(
                {
                    "name": "food_suitability_model",
                    "kind": "model",
                    "path": str(path),
                    "error": (
                        "Expected the 21-feature per-food suitability model "
                        "(trained on patient_data.csv + environment_data.csv + "
                        "food_data.csv). This file has "
                        f"{len(features)} feature(s). Missing: "
                        + ", ".join(missing)
                    ),
                }
            )
            self.models.pop("suitability", None)
            return

        classes = list(getattr(model, "classes_", []))
        if classes and not set(map(int, classes)).issubset({0, 1, 2}):
            self.asset_errors.append(
                {
                    "name": "food_suitability_model",
                    "kind": "model",
                    "path": str(path),
                    "error": f"Unexpected target classes: {classes}. Expected 0/1/2.",
                }
            )
            self.models.pop("suitability", None)

    def _load_food_catalogue(self) -> None:
        if not FOOD_DATA_PATH.exists():
            self.asset_errors.append(
                {
                    "name": "food_catalogue",
                    "kind": "data",
                    "path": str(FOOD_DATA_PATH),
                    "error": "File not found.",
                }
            )
            return

        try:
            frame = pd.read_csv(FOOD_DATA_PATH)
        except Exception as exc:  # noqa: BLE001
            self.asset_errors.append(
                {
                    "name": "food_catalogue",
                    "kind": "data",
                    "path": str(FOOD_DATA_PATH),
                    "error": f"Could not read CSV: {exc}",
                }
            )
            return

        missing = [c for c in FOOD_DATA_COLUMNS if c not in frame.columns]
        if missing:
            self.asset_errors.append(
                {
                    "name": "food_catalogue",
                    "kind": "data",
                    "path": str(FOOD_DATA_PATH),
                    "error": "Missing columns: " + ", ".join(missing),
                }
            )
            return

        for column in FOOD_NUMERIC_COLUMNS:
            frame[column] = pd.to_numeric(frame[column], errors="coerce")

        before = len(frame)
        frame = frame.dropna(
            subset=["food_id", "food_name", "category", "calories"]
        )
        frame = frame[frame["calories"] > 0].copy()
        dropped = before - len(frame)
        if dropped:
            self.load_warnings.append(
                f"Dropped {dropped} food row(s) with missing or non-positive calories."
            )

        for column in FOOD_NUMERIC_COLUMNS:
            frame[column] = frame[column].fillna(0.0)

        self.foods = []
        for record in frame.to_dict("records"):
            food = {
                "food_id": str(record["food_id"]).strip(),
                "food_name": str(record["food_name"]).strip(),
                "category": str(record["category"]).strip(),
                "cuisine": str(record["cuisine"]).strip(),
            }
            for column in FOOD_NUMERIC_COLUMNS:
                food[column] = float(record[column])
            self.foods.append(food)

        self.food_by_id = {f["food_id"]: f for f in self.foods}

        if not self.foods:
            self.asset_errors.append(
                {
                    "name": "food_catalogue",
                    "kind": "data",
                    "path": str(FOOD_DATA_PATH),
                    "error": "No usable food rows remain after cleaning.",
                }
            )

    def _load_reference(self, path, label: str) -> Optional[pd.DataFrame]:
        if not path.exists():
            self.load_warnings.append(
                f"Optional reference file not found: {path}. "
                f"Lookups from {label} are disabled."
            )
            return None

        try:
            frame = pd.read_csv(path)
        except Exception as exc:  # noqa: BLE001
            self.load_warnings.append(
                f"Could not read {label} at {path}: {exc}. Lookups are disabled."
            )
            return None

        if "patient_id" not in frame.columns:
            self.load_warnings.append(
                f"{label} at {path} has no 'patient_id' column. Lookups are disabled."
            )
            return None

        frame["patient_id"] = frame["patient_id"].astype(str).str.strip().str.upper()
        return frame

    # -- health ------------------------------------------------------------

    def health(self) -> Dict[str, Any]:
        import sklearn  # local import keeps start-up cheap

        try:
            import lightgbm

            lightgbm_version = lightgbm.__version__
        except Exception:  # noqa: BLE001
            lightgbm_version = "not importable"

        def model_status(key: str, path) -> Dict[str, Any]:
            return {
                "path": self.model_paths.get(key, str(path)),
                "loaded": key in self.models,
            }

        return {
            "status": "ok" if not self.asset_errors else "degraded",
            "service": SERVICE_NAME,
            "version": SERVICE_VERSION,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "python": platform.python_version(),
            "dependencies": {
                "scikit_learn": sklearn.__version__,
                "pandas": pd.__version__,
                "numpy": np.__version__,
                "lightgbm": lightgbm_version,
            },
            "models": {
                "diet_type_model": model_status("diet", DIET_MODEL_PATH),
                "food_model": model_status("food", FOOD_MODEL_PATH),
                "meal_type_model": model_status("meal", MEAL_MODEL_PATH),
                "food_suitability_model": model_status(
                    "suitability", SUITABILITY_MODEL_CANDIDATES[0]
                ),
            },
            "data": {
                "food_catalogue": {
                    "path": str(FOOD_DATA_PATH),
                    "available": bool(self.foods),
                    "foods": len(self.foods),
                },
                "patient_reference": {
                    "path": str(PATIENT_DATA_PATH),
                    "available": self.patient_df is not None,
                    "rows": 0 if self.patient_df is None else int(len(self.patient_df)),
                },
                "environment_reference": {
                    "path": str(ENVIRONMENT_DATA_PATH),
                    "available": self.environment_df is not None,
                    "rows": 0
                    if self.environment_df is None
                    else int(len(self.environment_df)),
                },
                "training_labels": {
                    "path": str(FOOD_LABELS_PATH),
                    "available": self.food_labels_available,
                },
            },
            "missing_or_invalid": self.asset_errors,
            "warnings": self.load_warnings + self._version_warnings(),
            "endpoints": [
                "GET  /health",
                "GET  /foods",
                "GET  /food-info?name=Oats",
                "POST /predict-plan",
                "POST /predict-plan?format=csv",
            ],
        }

    # -- public catalogue helpers -----------------------------------------

    def catalogue(self) -> List[Dict[str, Any]]:
        self._assert_assets()
        return [dict(food) for food in self.foods]

    def food_info(self, name: Any) -> Optional[Dict[str, Any]]:
        self._assert_assets()
        query = _text(name).lower()
        if not query:
            return None

        exact = [f for f in self.foods if f["food_name"].lower() == query]
        if exact:
            return dict(exact[0])

        partial = [f for f in self.foods if query in f["food_name"].lower()]
        if partial:
            return dict(partial[0])

        query_tokens = set(re.findall(r"[a-z0-9]+", query))
        best = None
        best_overlap = 0
        for food in self.foods:
            tokens = set(re.findall(r"[a-z0-9]+", food["food_name"].lower()))
            overlap = len(query_tokens & tokens)
            if overlap > best_overlap:
                best, best_overlap = food, overlap
        return dict(best) if best else None

    # -- main entry point --------------------------------------------------

    def predict_plan(self, payload: Any) -> Dict[str, Any]:
        self._assert_assets()

        if not isinstance(payload, dict):
            raise InputError(["Request body must be a JSON object."])

        prepared = self._prepare_input(payload)
        prediction = self._predict_models(prepared)
        prepared["context"]["diet_type"] = prediction["recommended_diet"]["value"]

        scored, excluded = self._score_foods(prepared, prediction)
        days, plan_warnings = self._select_week(prepared, prediction, scored)

        target = float(prepared["patient"]["daily_calorie_target"])
        week_totals = _sum_nutrition(day["totals"] for day in days)
        daily_average = {
            key: round(value / 7.0, 1) for key, value in week_totals.items()
        }
        daily_average["calories"] = round(week_totals["calories"] / 7.0)

        warnings_out = (
            prepared["warnings"] + plan_warnings + self._global_warnings()
        )

        adherence = (
            round(week_totals["calories"] / (target * 7.0) * 100.0, 1)
            if target > 0
            else 0.0
        )
        if adherence < 85.0 or adherence > 115.0:
            warnings_out.append(
                f"Weekly average is {adherence}% of the calorie target. "
                "The catalogue's serving caps may make the target hard to reach."
            )

        if prepared["defaulted_fields"]:
            warnings_out.append(
                "Default values were used for: "
                + ", ".join(prepared["defaulted_fields"])
                + "."
            )

        return {
            "success": True,
            "service": {
                "name": SERVICE_NAME,
                "version": SERVICE_VERSION,
            },
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "patient": prepared["patient"],
            "environment": prepared["environment_out"],
            "reference_data_used": prepared["reference_used"],
            "model_prediction": prediction,
            "plan": {
                "days": days,
                "slot_labels": dict(SLOT_LABELS),
                "target_calories_per_day": round(target),
                "week_totals": week_totals,
                "daily_average": daily_average,
                "average_adherence_pct": adherence,
                "serving_basis": (
                    "Nutrition values from food_data.csv are treated as per 100 g "
                    "and scaled by serving_g."
                ),
            },
            "excluded_foods": excluded,
            "warnings": warnings_out,
        }

    # -- input handling ----------------------------------------------------

    def _prepare_input(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        raw = {str(key).strip(): value for key, value in payload.items()}
        errors: List[str] = []
        warnings_out: List[str] = []

        patient_ref = self._resolve_patient_ref(raw)
        reference_used: Dict[str, Any] = {
            "patient_data": None,
            "environment_data": None,
        }

        if patient_ref:
            reference = self._reference_patient(patient_ref)
            if reference is None:
                warnings_out.append(
                    f"patient_ref '{patient_ref}' was not found in patient_data.csv; "
                    "no reference values were applied."
                )
            else:
                reference_used["patient_data"] = patient_ref
                for field in (
                    "age",
                    "gender",
                    "bmi",
                    "activity_level",
                    "medical_history",
                    "symptoms",
                    "allergies",
                ):
                    if _blank(raw.get(field)) and not _blank(reference.get(field)):
                        raw[field] = reference[field]
                        warnings_out.append(
                            f"Filled '{field}' from patient_data.csv row {patient_ref}."
                        )

        environment = self._prepare_environment(raw, patient_ref, errors, warnings_out)
        if reference_used["patient_data"] is not None or environment["used_reference"]:
            reference_used["environment_data"] = (
                patient_ref if environment["used_reference"] else None
            )

        # -- required presence --
        for field in REQUIRED_INPUTS:
            if _blank(raw.get(field)):
                errors.append(f"'{field}' is required.")

        # -- coercion --
        age = self._number("age", raw.get("age"), errors)
        height_cm = self._number("height_cm", raw.get("height_cm"), errors)
        weight_kg = self._number("weight_kg", raw.get("weight_kg"), errors)

        gender = self._enum("gender", raw.get("gender"), errors)
        activity_level = self._enum(
            "activity_level", raw.get("activity_level"), errors
        )
        diet_preference = self._enum(
            "diet_preference", raw.get("diet_preference"), errors
        )
        goal = self._enum("goal", raw.get("goal"), errors)
        season = self._enum("season", environment["season"], errors)
        location_type = self._enum(
            "location_type", environment["location_type"], errors
        )

        health_flags = {
            field: self._yes_no(field, raw.get(field), errors)
            for field in YES_NO_INPUTS
        }

        bmi_given = not _blank(raw.get("bmi"))
        bmi = self._number("bmi", raw.get("bmi"), errors)
        if bmi is None and not _blank(height_cm) and not _blank(weight_kg):
            bmi = round(weight_kg / ((height_cm / 100.0) ** 2), 1)

        defaulted_fields: List[str] = []

        def optional_number(field: str, default: float) -> float:
            if _blank(raw.get(field)):
                defaulted_fields.append(field)
                return float(default)
            return float(self._number(field, raw.get(field), errors) or default)

        daily_steps = optional_number(
            "daily_steps", LIFESTYLE_DEFAULTS["daily_steps"]
        )
        sleep_hours = optional_number(
            "sleep_hours", LIFESTYLE_DEFAULTS["sleep_hours"]
        )
        water_intake = optional_number(
            "water_intake_liters", LIFESTYLE_DEFAULTS["water_intake_liters"]
        )

        exercise_hours = (
            float(EXERCISE_BY_ACTIVITY.get(activity_level, 1.0))
            if _blank(raw.get("exercise_hours"))
            else float(self._number("exercise_hours", raw.get("exercise_hours"), errors) or 0)
        )
        if _blank(raw.get("exercise_hours")):
            defaulted_fields.append("exercise_hours")

        labs = {
            field: optional_number(field, default)
            for field, default in LAB_DEFAULTS.items()
        }

        calorie_target_given = not _blank(raw.get("daily_calorie_target"))
        calorie_target = self._number(
            "daily_calorie_target", raw.get("daily_calorie_target"), errors
        )
        if calorie_target is None and not any(
            value is None for value in (age, height_cm, weight_kg, activity_level, goal)
        ):
            female = str(gender or "").lower().startswith("f")
            bmr = (
                10 * float(weight_kg)
                + 6.25 * float(height_cm)
                - 5 * float(age)
                + (-161 if female else 5)
            )
            target = bmr * CALORIE_FACTOR.get(activity_level, 1.55)
            if goal == "Weight_Loss":
                target -= 500
            elif goal == "Muscle_Gain":
                target += 300
            calorie_target = max(1200.0, round(target))
            defaulted_fields.append("daily_calorie_target")

        if errors:
            raise InputError(errors)

        # At this point every required value is present and in range.
        assert age is not None and height_cm is not None and weight_kg is not None
        assert bmi is not None and calorie_target is not None
        assert gender and activity_level and diet_preference and goal

        medical_history = _text(raw.get("medical_history"), "None")
        symptoms = _text(raw.get("symptoms"), "None")
        allergies_text = _text(raw.get("allergies"), "None")
        restrictions_text = _text(raw.get("dietary_restrictions"), "None")
        preferred_cuisine = _text(raw.get("preferred_cuisine"), "Indian")

        allergy_tags = self._parse_allergy_tags(allergies_text)
        restrictions = self._parse_restrictions(restrictions_text)

        patient = {
            "patient_ref": patient_ref,
            "age": int(age),
            "gender": gender,
            "height_cm": round(float(height_cm), 1),
            "weight_kg": round(float(weight_kg), 1),
            "bmi": round(float(bmi), 1),
            "bmi_supplied": bmi_given,
            "activity_level": activity_level,
            "diet_preference": diet_preference,
            "goal": goal,
            "daily_calorie_target": round(float(calorie_target)),
            "calorie_target_supplied": calorie_target_given,
            "health_flags": {
                "diabetes": health_flags["diabetes"],
                "hypertension": health_flags["hypertension"],
                "cardiovascular_disease": health_flags["cardiovascular_disease"],
            },
            "allergies": sorted(allergy_tags),
            "dietary_restrictions": sorted(restrictions),
            "medical_history": medical_history,
            "symptoms": symptoms,
            "preferred_cuisine": preferred_cuisine,
        }

        trio_row = self._build_trio_row(
            age=float(age),
            height_cm=float(height_cm),
            weight_kg=float(weight_kg),
            bmi=float(bmi),
            daily_steps=daily_steps,
            exercise_hours=exercise_hours,
            sleep_hours=sleep_hours,
            water_intake=water_intake,
            fasting_glucose=labs["fasting_glucose"],
            hba1c=labs["hba1c"],
            systolic_bp=labs["systolic_bp"],
            diastolic_bp=labs["diastolic_bp"],
            total_cholesterol=labs["total_cholesterol"],
            ldl=labs["ldl"],
            hdl=labs["hdl"],
            triglycerides=labs["triglycerides"],
            calorie_target=float(calorie_target),
            gender=gender,
            activity_level=activity_level,
            diet_preference=diet_preference,
            health_flags=health_flags,
            goal=goal,
            medical_history=medical_history,
            symptoms=symptoms,
            allergies=allergies_text,
            restrictions=restrictions_text,
            preferred_cuisine=preferred_cuisine,
        )

        suit_base = {
            "age": int(age),
            "gender": gender,
            "medical_history": self._map_medical_history(medical_history),
            "symptoms": self._map_symptom(symptoms),
            "bmi": round(float(bmi), 1),
            "activity_level": activity_level,
            "allergies": self._map_allergy(allergy_tags),
            "temperature": float(environment["temperature"]),
            "humidity": float(environment["humidity"]),
            "season": season,
            "location_type": location_type,
        }

        if health_flags["hypertension"] == "Yes" and labs["systolic_bp"] <= labs["diastolic_bp"]:
            warnings_out.append(
                "Systolic blood pressure is not greater than diastolic; "
                "please re-check the recorded vitals."
            )
        if health_flags["diabetes"] == "Yes" and labs["fasting_glucose"] < 126:
            warnings_out.append(
                "Diabetes is marked Yes but fasting glucose is below 126 mg/dL; "
                "the plan follows the recorded diagnosis."
            )

        environment_out = {
            "temperature_c": round(float(environment["temperature"]), 1),
            "humidity": round(float(environment["humidity"]), 1),
            "season": season,
            "location_type": location_type,
            "source": environment["source"],
        }

        context = {
            "diet_preference": diet_preference,
            "allergy_tags": allergy_tags,
            "restrictions": restrictions,
            "diabetes": health_flags["diabetes"],
            "hypertension": health_flags["hypertension"],
            "cardiovascular_disease": health_flags["cardiovascular_disease"],
            "diet_type": None,
        }

        return {
            "patient": patient,
            "trio": trio_row,
            "suit_base": suit_base,
            "context": context,
            "environment_out": environment_out,
            "reference_used": reference_used,
            "warnings": warnings_out,
            "defaulted_fields": defaulted_fields,
        }

    def _prepare_environment(
        self,
        raw: Dict[str, Any],
        patient_ref: Optional[str],
        errors: List[str],
        warnings_out: List[str],
    ) -> Dict[str, Any]:
        values = dict(ENVIRONMENT_DEFAULTS)
        source = "defaults"

        reference = self._reference_environment(patient_ref) if patient_ref else None
        if reference:
            for field in ENVIRONMENT_DEFAULTS:
                if not _blank(reference.get(field)):
                    values[field] = reference[field]
            source = f"environment_data.csv:{patient_ref}"

        for field in ENVIRONMENT_DEFAULTS:
            if not _blank(raw.get(field)):
                values[field] = raw[field]
                source = "request"

        temperature = self._number("temperature", values["temperature"], errors)
        humidity = self._number("humidity", values["humidity"], errors)

        if source == "defaults":
            warnings_out.append(
                "No environment data supplied and no environment_data.csv row "
                "matched; seasonal defaults were used."
            )

        return {
            "temperature": ENVIRONMENT_DEFAULTS["temperature"]
            if temperature is None
            else temperature,
            "humidity": ENVIRONMENT_DEFAULTS["humidity"] if humidity is None else humidity,
            "season": values["season"],
            "location_type": values["location_type"],
            "source": source,
            "used_reference": source.startswith("environment_data.csv"),
        }

    def _build_trio_row(self, **values) -> Dict[str, Any]:
        row: Dict[str, Any] = {
            "age": values["age"],
            "height_cm": values["height_cm"],
            "weight_kg": values["weight_kg"],
            "bmi": values["bmi"],
            "daily_steps": values["daily_steps"],
            "exercise_hours": values["exercise_hours"],
            "sleep_hours": values["sleep_hours"],
            "water_intake_liters": values["water_intake"],
            "fasting_glucose": values["fasting_glucose"],
            "hba1c": values["hba1c"],
            "systolic_bp": values["systolic_bp"],
            "diastolic_bp": values["diastolic_bp"],
            "total_cholesterol": values["total_cholesterol"],
            "ldl": values["ldl"],
            "hdl": values["hdl"],
            "triglycerides": values["triglycerides"],
            "daily_calorie_target": values["calorie_target"],
            "gender": values["gender"],
            "activity_level": values["activity_level"],
            "diet_preference": values["diet_preference"],
            "diabetes": values["health_flags"]["diabetes"],
            "hypertension": values["health_flags"]["hypertension"],
            "cardiovascular_disease": values["health_flags"]["cardiovascular_disease"],
            "goal": values["goal"],
        }
        row["medical_history"] = values["medical_history"]
        row["symptoms"] = values["symptoms"]
        row["dietary_restrictions"] = values["restrictions"]
        row["allergies"] = values["allergies"]
        row["preferred_cuisine"] = values["preferred_cuisine"]
        row["recommended_food"] = OPTIONAL_DEFAULTS_31["recommended_food"]
        row["meal_type"] = OPTIONAL_DEFAULTS_31["meal_type"]
        return row

    def _resolve_patient_ref(self, raw: Dict[str, Any]) -> Optional[str]:
        explicit = raw.get("patient_ref")
        if not _blank(explicit):
            normalised = self._normalise_ref(explicit)
            if normalised:
                return normalised

        # A numeric database id must never silently map onto a P### reference
        # row (that would mix two different patients). Only an explicit
        # patient_ref, or a P-prefixed patient_id string, enables lookup.
        patient_id = raw.get("patient_id")
        if isinstance(patient_id, str) and re.fullmatch(
            r"\s*P\d{1,4}\s*", patient_id, flags=re.IGNORECASE
        ):
            return self._normalise_ref(patient_id)
        return None

    @staticmethod
    def _normalise_ref(value: Any) -> Optional[str]:
        text = str(value).strip()
        if not text:
            return None
        if re.fullmatch(r"\d+", text):
            text = "P" + text.zfill(3)
        text = text.upper()
        return text if re.fullmatch(r"P\d{1,4}", text) else None

    def _reference_patient(self, ref: str) -> Optional[Dict[str, Any]]:
        if self.patient_df is None:
            return None
        rows = self.patient_df[self.patient_df["patient_id"] == ref]
        if rows.empty:
            return None
        row = rows.iloc[0]
        return {
            column: _native(row[column])
            for column in self.patient_df.columns
            if column != "patient_id"
        }

    def _reference_environment(self, ref: str) -> Optional[Dict[str, Any]]:
        if self.environment_df is None:
            return None
        rows = self.environment_df[self.environment_df["patient_id"] == ref]
        if rows.empty:
            return None
        row = rows.iloc[0]
        return {
            column: _native(row[column])
            for column in self.environment_df.columns
            if column != "patient_id"
        }

    # -- validation helpers ------------------------------------------------

    def _number(
        self,
        field: str,
        value: Any,
        errors: List[str],
    ) -> Optional[float]:
        if _blank(value):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            errors.append(f"'{field}' must be a number.")
            return None
        if not math.isfinite(number):
            errors.append(f"'{field}' must be a finite number.")
            return None
        limits = NUMERIC_LIMITS.get(field)
        if limits:
            low, high = limits
            if number < low or number > high:
                errors.append(f"'{field}' must be between {low} and {high}.")
                return None
        return number

    def _enum(self, field: str, value: Any, errors: List[str]) -> Optional[str]:
        if _blank(value):
            return None
        text = str(value).strip()
        allowed = ENUMS[field]
        for candidate in allowed:
            if text.lower() == candidate.lower():
                return candidate

        alias = VALUE_ALIASES.get(field, {}).get(text.lower())
        if alias is None:
            alias = VALUE_ALIASES.get(field, {}).get(
                text.lower().replace("_", " ").replace("-", " ")
            )
        if alias is not None:
            return alias

        errors.append(f"'{field}' must be one of: {', '.join(allowed)}.")
        return None

    def _yes_no(self, field: str, value: Any, errors: List[str]) -> Optional[str]:
        if isinstance(value, bool):
            return "Yes" if value else "No"
        if _blank(value):
            return None
        text = str(value).strip().lower()
        if text in {"yes", "y", "true", "1"}:
            return "Yes"
        if text in {"no", "n", "false", "0"}:
            return "No"
        errors.append(f"'{field}' must be Yes or No.")
        return None

    # -- vocabulary mapping ------------------------------------------------

    @staticmethod
    def _parse_allergy_tags(text: Any) -> Set[str]:
        raw = _text(text).lower()
        if not raw or raw == "none":
            return set()
        tags: Set[str] = set()
        for synonym, tag in ALLERGY_TAG_SYNONYMS.items():
            if re.search(rf"\b{re.escape(synonym)}", raw):
                tags.add(tag)
        return tags

    @staticmethod
    def _parse_restrictions(text: Any) -> Set[str]:
        raw = _text(text).lower()
        if not raw or raw == "none":
            return set()
        restrictions: Set[str] = set()
        if re.search(r"low[\s_-]*sodium|no[\s_-]*salt|salt[\s_-]*restrict", raw):
            restrictions.add("low_sodium")
        if re.search(r"low[\s_-]*sugar|no[\s_-]*sugar|sugar[\s_-]*restrict|diabet", raw):
            restrictions.add("low_sugar")
        if re.search(r"low[\s_-]*carb|keto", raw):
            restrictions.add("low_carb")
        if re.search(r"high[\s_-]*protein", raw):
            restrictions.add("high_protein")
        return restrictions

    @staticmethod
    def _map_medical_history(text: Any) -> str:
        raw = _text(text).lower()
        for pattern, label in MEDICAL_HISTORY_PATTERNS:
            if pattern in raw:
                return label
        return "None"

    @staticmethod
    def _map_symptom(text: Any) -> str:
        raw = _text(text).lower()
        for pattern, label in SYMPTOM_PATTERNS:
            if pattern in raw:
                return label
        return "None"

    @staticmethod
    def _map_allergy(tags: Set[str]) -> str:
        labels = {"egg": "Egg", "milk": "Milk", "nuts": "Nuts"}
        for tag in SUITABILITY_ALLERGY_ORDER:
            if tag in tags:
                return labels[tag]
        return "None"

    # -- model prediction --------------------------------------------------

    def _predict_models(self, prepared: Dict[str, Any]) -> Dict[str, Any]:
        frame = pd.DataFrame([prepared["trio"]])

        labels = {
            "diet": "recommended_diet",
            "food": "recommended_food",
            "meal": "meal_type",
        }
        output: Dict[str, Any] = {}

        for key, output_field in labels.items():
            model = self.models[key]
            raw_columns = getattr(model, "feature_names_in_", None)
            columns = [] if raw_columns is None else list(raw_columns)
            if not columns:
                raise PlanError(
                    f"The {key} model does not expose feature_names_in_ and "
                    "cannot be validated."
                )

            missing = [c for c in columns if c not in frame.columns]
            if missing:
                raise PlanError(
                    f"The {key} model expects columns that were not built.",
                    details=missing,
                )

            X = frame.reindex(columns=columns)
            try:
                prediction = model.predict(X)[0]
            except Exception as exc:  # noqa: BLE001
                raise PlanError(
                    f"The {key} model failed during prediction: {exc}"
                ) from exc

            entry: Dict[str, Any] = {"value": _native(prediction)}

            if hasattr(model, "predict_proba"):
                try:
                    probabilities = model.predict_proba(X)[0]
                    classes = [_native(c) for c in model.classes_]
                    ranked = sorted(
                        zip(classes, probabilities), key=lambda pair: -float(pair[1])
                    )
                    entry["confidence"] = round(float(ranked[0][1]), 4)
                    entry["top_3"] = [
                        {"label": label, "probability": round(float(prob), 4)}
                        for label, prob in ranked[:3]
                    ]
                except Exception:  # noqa: BLE001 - confidence is optional
                    pass

            output[output_field] = entry

        return output

    # -- food scoring ------------------------------------------------------

    def _score_foods(
        self,
        prepared: Dict[str, Any],
        prediction: Dict[str, Any],
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        model = self.models.get("suitability")
        if model is None:
            raise AssetError(self.asset_errors)

        context = prepared["context"]
        allowed: List[Dict[str, Any]] = []
        excluded: List[Dict[str, Any]] = []

        for food in self.foods:
            reasons = self._exclusion_reasons(food, context)
            if reasons:
                excluded.append(
                    {
                        "food_id": food["food_id"],
                        "food_name": food["food_name"],
                        "reasons": reasons,
                    }
                )
            else:
                allowed.append(food)

        if not allowed:
            raise PlanError(
                "No foods remain after applying diet preference, allergy and "
                "safety rules.",
                details=[
                    f"{len(excluded)} catalogue food(s) were excluded.",
                    "Relax allergies/diet preference or extend food_data.csv.",
                ],
            )

        base = prepared["suit_base"]
        rows = []
        for food in allowed:
            row = dict(base)
            row.update(
                {
                    "food_name": food["food_name"],
                    "category": food["category"],
                    "calories": food["calories"],
                    "protein": food["protein"],
                    "carbs": food["carbs"],
                    "fat": food["fat"],
                    "fiber": food["fiber"],
                    "sugar": food["sugar"],
                    "sodium": food["sodium"],
                    "cuisine": food["cuisine"],
                }
            )
            rows.append(row)

        raw_columns = getattr(model, "feature_names_in_", None)
        columns = [] if raw_columns is None else list(raw_columns)
        frame = pd.DataFrame(rows).reindex(columns=columns)

        try:
            probabilities = model.predict_proba(frame)
            classes = [int(c) for c in model.classes_]
        except Exception as exc:  # noqa: BLE001
            raise PlanError(
                f"The food suitability model failed during prediction: {exc}"
            ) from exc

        recommended_food = prediction.get("recommended_food", {}).get("value")
        diet_type = prediction.get("recommended_diet", {}).get("value")

        scored: List[Dict[str, Any]] = []
        for food, distribution in zip(allowed, probabilities):
            probabilities_by_class = {
                class_id: float(prob)
                for class_id, prob in zip(classes, distribution)
            }
            expected = sum(
                class_id * prob
                for class_id, prob in probabilities_by_class.items()
            )
            probability_suitable = sum(
                prob
                for class_id, prob in probabilities_by_class.items()
                if class_id >= 1
            )
            best_class = max(probabilities_by_class, key=probabilities_by_class.get)

            base_score = 0.6 * (expected / 2.0) + 0.4 * probability_suitable
            bonus = self._nutrition_bonus(food, diet_type, context)
            if recommended_food and food["food_name"] == recommended_food:
                bonus += 0.25

            item = dict(food)
            item["_score"] = round(base_score + bonus, 6)
            item["suitability"] = {
                "class": best_class,
                "expected_score": round(expected, 4),
                "probability_suitable": round(probability_suitable, 4),
                "probabilities": {
                    str(class_id): round(prob, 4)
                    for class_id, prob in sorted(probabilities_by_class.items())
                },
            }
            scored.append(item)

        return scored, excluded

    @staticmethod
    def _exclusion_reasons(food: Dict[str, Any], context: Dict[str, Any]) -> List[str]:
        reasons: List[str] = []
        food_id = food["food_id"]

        if food_id in JUNK_FOOD_IDS:
            reasons.append("excluded_unhealthy")

        tags = FOOD_TAGS.get(food_id, set())
        preference = context["diet_preference"]

        if preference == "Vegan" and tags & ANIMAL_TAGS:
            reasons.append("vegan_exclusion")
        elif preference == "Vegetarian" and tags & VEGETARIAN_BLOCKED_TAGS:
            reasons.append("vegetarian_exclusion")

        matched_allergies = tags & context["allergy_tags"]
        if matched_allergies:
            reasons.append("allergy:" + ",".join(sorted(matched_allergies)))

        return reasons

    @staticmethod
    def _nutrition_bonus(
        food: Dict[str, Any], diet_type: Any, context: Dict[str, Any]
    ) -> float:
        bonus = 0.0
        diet = str(diet_type or "")

        if diet in {"Low_Sodium", "Low_Carb_Low_Sodium"}:
            bonus += 0.15 if food["sodium"] <= 100 else -0.20
        if diet == "Low_Carb":
            bonus += 0.15 if food["carbs"] <= 20 else -0.20
        if diet == "Calorie_Controlled":
            bonus += 0.10 if food["calories"] <= 200 else -0.15
        if diet == "Balanced":
            bonus += 0.10 if food["fiber"] >= 2 else 0.0

        if context["diabetes"] == "Yes":
            bonus += 0.15 if food["sugar"] <= 8 else -0.25
        if context["hypertension"] == "Yes":
            bonus += 0.15 if food["sodium"] <= 200 else -0.25
        if context["cardiovascular_disease"] == "Yes":
            bonus += 0.10 if food["fat"] <= 10 else -0.20

        restrictions = context["restrictions"]
        if "low_sodium" in restrictions:
            bonus += 0.10 if food["sodium"] <= LOW_SODIUM_MAX_MG else -0.15
        if "low_sugar" in restrictions:
            bonus += 0.10 if food["sugar"] <= LOW_SUGAR_MAX_G else -0.15
        if "low_carb" in restrictions:
            bonus += 0.10 if food["carbs"] <= LOW_CARB_MAX_G else -0.15
        if "high_protein" in restrictions:
            bonus += 0.10 if food["protein"] >= 15 else 0.0

        return bonus

    # -- weekly selection --------------------------------------------------

    def _select_week(
        self,
        prepared: Dict[str, Any],
        prediction: Dict[str, Any],
        scored: List[Dict[str, Any]],
    ) -> Tuple[List[Dict[str, Any]], List[str]]:
        role_pool: Dict[str, List[Dict[str, Any]]] = {}
        for food in scored:
            role = CATEGORY_TO_ROLE.get(food["category"])
            if role:
                role_pool.setdefault(role, []).append(food)

        for role in role_pool:
            role_pool[role].sort(key=lambda f: (-f["_score"], f["food_id"]))

        missing_roles = [role for role in REQUIRED_ROLES if not role_pool.get(role)]
        if missing_roles:
            raise PlanError(
                "The food catalogue cannot build a complete plan.",
                details=[
                    "No allowed food for role: " + ", ".join(missing_roles),
                    "Check diet preference/allergies or extend food_data.csv.",
                ],
            )

        if not role_pool.get("fruit") and not role_pool.get("snack"):
            raise PlanError(
                "No fruit or snack foods are available after filtering.",
                details=["Add fruit/snack rows to food_data.csv or relax filters."],
            )

        seed = self._plan_seed(prepared, prediction)
        rng = random.Random(seed)

        target = float(prepared["patient"]["daily_calorie_target"])
        usage: Counter = Counter()
        slot_role_usage: Counter = Counter()
        yesterday: Set[str] = set()
        days: List[Dict[str, Any]] = []
        warnings_out: List[str] = []

        for day_index in range(7):
            today: Set[str] = set()
            meals: List[Dict[str, Any]] = []

            for slot in SLOTS:
                picks: List[Tuple[str, Dict[str, Any]]] = []

                for role in SLOT_TEMPLATE[slot]:
                    pool = role_pool.get(role) or []

                    if slot == "breakfast" and role == "protein":
                        pool = [
                            food
                            for food in pool
                            if food["food_name"] in BREAKFAST_PROTEIN_PREFERRED
                        ]

                    if not pool:
                        continue

                    fresh_pool = [f for f in pool if f["food_id"] not in today]
                    candidate_pool = fresh_pool or pool

                    # Spread each slot/role's options across the week instead of
                    # repeating the single highest-scoring food every day. The
                    # counter is per slot+role so a food used at breakfast does
                    # not consume the lunch rotation budget.
                    per_food_cap = max(2, math.ceil(7 / len(pool)))
                    under_cap = [
                        food
                        for food in candidate_pool
                        if slot_role_usage[(slot, role, food["food_id"])]
                        < per_food_cap
                    ]
                    if under_cap:
                        candidate_pool = under_cap

                    def adjusted(food: Dict[str, Any]) -> float:
                        score = float(food["_score"])
                        score -= 0.30 * usage[food["food_id"]]
                        if food["food_id"] in yesterday:
                            score -= 0.75
                        score += rng.uniform(-0.01, 0.01)
                        return score

                    chosen = max(candidate_pool, key=adjusted)
                    picks.append((role, chosen))
                    today.add(chosen["food_id"])
                    slot_role_usage[(slot, role, chosen["food_id"])] += 1

                if not picks:
                    raise PlanError(
                        f"No allowed food is available for the '{slot}' slot.",
                        details=[f"Slot template: {', '.join(SLOT_TEMPLATE[slot])}"],
                    )

                meals.append(self._build_meal(slot, picks, target))

            usage.update(today)
            yesterday = today

            day_totals = _sum_nutrition(meal["totals"] for meal in meals)
            difference = round(day_totals["calories"] - target)
            adherence = (
                round(day_totals["calories"] / target * 100.0, 1) if target else 0.0
            )

            days.append(
                {
                    "day": day_index + 1,
                    "day_name": DAY_NAMES[day_index],
                    "meals": meals,
                    "totals": day_totals,
                    "target_calories": round(target),
                    "difference_calories": difference,
                    "adherence_pct": adherence,
                }
            )

        # Variety diagnostics: the 28-food catalogue cannot always provide
        # seven distinct options per role.
        for role, pool in role_pool.items():
            used = len(
                {
                    item["food_id"]
                    for day in days
                    for meal in day["meals"]
                    for item in meal["items"]
                    if item["role"] == role
                }
            )
            expected_variety = min(7, len(pool))
            if used < expected_variety:
                warnings_out.append(
                    f"Limited variety for role '{role}': {used} of "
                    f"{expected_variety} possible options were used in 7 days."
                )

        return days, warnings_out

    def _build_meal(
        self,
        slot: str,
        picks: Sequence[Tuple[str, Dict[str, Any]]],
        target: float,
    ) -> Dict[str, Any]:
        slot_calories = float(target) * SLOT_CALORIE_SHARE[slot]
        weights = {
            role: float(ROLE_WEIGHTS[slot].get(role, 1.0)) for role, _ in picks
        }
        total_weight = sum(weights.values()) or 1.0

        raw_items: List[Dict[str, Any]] = []
        for role, food in picks:
            share = slot_calories * weights[role] / total_weight
            calories_per_100g = float(food["calories"]) or 100.0
            grams = share / (calories_per_100g / 100.0)
            raw_items.append(
                {
                    "role": role,
                    "food": food,
                    "serving_g": _clamp_grams(grams),
                }
            )

        # Second pass: scale towards the slot allowance without hitting the
        # per-item serving ceiling too often.
        current = sum(
            _nutrition(item["food"], item["serving_g"])["calories"]
            for item in raw_items
        )
        if current > 0:
            ratio = min(1.60, max(0.70, slot_calories / current))
            if abs(ratio - 1.0) > 0.02:
                for item in raw_items:
                    item["serving_g"] = _clamp_grams(item["serving_g"] * ratio)

        items = []
        for item in raw_items:
            food = item["food"]
            nutrition = _nutrition(food, item["serving_g"])
            items.append(
                {
                    "food_id": food["food_id"],
                    "food_name": food["food_name"],
                    "category": food["category"],
                    "role": item["role"],
                    "serving_g": item["serving_g"],
                    **nutrition,
                    "suitability_class": food["suitability"]["class"],
                    "suitability_score": food["suitability"]["expected_score"],
                }
            )

        return {
            "slot": slot,
            "slot_label": SLOT_LABELS[slot],
            "items": items,
            "totals": _sum_nutrition(items),
        }

    @staticmethod
    def _plan_seed(
        prepared: Dict[str, Any], prediction: Dict[str, Any]
    ) -> int:
        patient = prepared["patient"]
        seed_payload = {
            "age": patient["age"],
            "gender": patient["gender"],
            "height_cm": patient["height_cm"],
            "weight_kg": patient["weight_kg"],
            "activity_level": patient["activity_level"],
            "diet_preference": patient["diet_preference"],
            "goal": patient["goal"],
            "calorie_target": patient["daily_calorie_target"],
            "health_flags": patient["health_flags"],
            "allergies": patient["allergies"],
            "restrictions": patient["dietary_restrictions"],
            "diet_type": prediction["recommended_diet"]["value"],
            "food": prediction["recommended_food"]["value"],
        }
        digest = hashlib.sha256(
            json.dumps(seed_payload, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        return int(digest[:16], 16)

    # -- other -------------------------------------------------------------

    def _global_warnings(self) -> List[str]:
        output = list(self._version_warnings())
        output.extend(self.load_warnings)
        return output

    def _version_warnings(self) -> List[str]:
        if not self.trained_sklearn_versions:
            return []
        try:
            import sklearn

            running = sklearn.__version__
        except Exception:  # noqa: BLE001
            running = "unknown"

        trained = ", ".join(sorted(self.trained_sklearn_versions))
        if trained == running:
            return []
        return [
            f"Model files were serialized with scikit-learn {trained}; this "
            f"service is running {running}. Loading works, but install the "
            "training version for bit-identical predictions."
        ]

    def _assert_assets(self) -> None:
        if self.asset_errors:
            raise AssetError(self.asset_errors)

    def plan_to_csv(self, result: Dict[str, Any]) -> str:
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(
            [
                "day",
                "day_name",
                "meal_slot",
                "meal_label",
                "food_id",
                "food_name",
                "category",
                "serving_g",
                "calories_kcal",
                "protein_g",
                "carbs_g",
                "fat_g",
                "fiber_g",
                "sugar_g",
                "sodium_mg",
            ]
        )

        for day in result["plan"]["days"]:
            for meal in day["meals"]:
                for item in meal["items"]:
                    writer.writerow(
                        [
                            day["day"],
                            day["day_name"],
                            meal["slot"],
                            meal["slot_label"],
                            item["food_id"],
                            item["food_name"],
                            item["category"],
                            item["serving_g"],
                            item["calories"],
                            item["protein_g"],
                            item["carbs_g"],
                            item["fat_g"],
                            item["fiber_g"],
                            item["sugar_g"],
                            item["sodium_mg"],
                        ]
                    )

        return buffer.getvalue()
