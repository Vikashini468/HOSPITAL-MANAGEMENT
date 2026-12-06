"""
Central configuration for the standalone NALAM AI diet plan service.

All paths are resolved relative to this file, so the service can be started
from any working directory:

    python "AI Service/diet_plan_service/app.py"

Nothing here points outside the NALAM AI project. Every path can be overridden
with an environment variable without editing this file.

Model files (read-only, never re-trained):
    AI Service/diet/models/diet_recommendation_model.pkl   diet type classifier
    AI Service/diet/models/food_recommendation_model.pkl   food classifier
    AI Service/diet/models/meal_type_model.pkl             meal type classifier
    diet_recommendation_model .pkl                         per-food suitability

Note the trailing space in the last filename. It is the name that currently
exists on disk. The service also accepts the same file without the space, and
the DIET_PLAN_SUITABILITY_MODEL environment variable can point anywhere.
"""

from __future__ import annotations

import os
from pathlib import Path

SERVICE_VERSION = "1.0.0"
SERVICE_NAME = "nalam-diet-plan"

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
SERVICE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SERVICE_DIR.parents[1]
AI_DIET_DIR = PROJECT_ROOT / "AI Service" / "diet"
MODEL_DIR = AI_DIET_DIR / "models"


def _env_path(var: str, default: Path) -> Path:
    value = os.environ.get(var)
    if value:
        return Path(value).expanduser().resolve()
    return default


DIET_MODEL_PATH = _env_path(
    "DIET_PLAN_DIET_MODEL", MODEL_DIR / "diet_recommendation_model.pkl"
)
FOOD_MODEL_PATH = _env_path(
    "DIET_PLAN_FOOD_MODEL", MODEL_DIR / "food_recommendation_model.pkl"
)
MEAL_MODEL_PATH = _env_path(
    "DIET_PLAN_MEAL_MODEL", MODEL_DIR / "meal_type_model.pkl"
)

# The suitability ranker is the 21-feature model trained on
# patient_data.csv + environment_data.csv + food_data.csv (food_labels.csv).
_suitability_override = os.environ.get("DIET_PLAN_SUITABILITY_MODEL")
if _suitability_override:
    SUITABILITY_MODEL_CANDIDATES = [Path(_suitability_override).expanduser().resolve()]
else:
    SUITABILITY_MODEL_CANDIDATES = [
        PROJECT_ROOT / "diet_recommendation_model .pkl",
        PROJECT_ROOT / "diet_recommendation_model.pkl",
        MODEL_DIR / "diet_recommendation_model.pkl",
    ]

FOOD_DATA_PATH = _env_path("DIET_PLAN_FOOD_DATA", PROJECT_ROOT / "food_data.csv")
PATIENT_DATA_PATH = _env_path(
    "DIET_PLAN_PATIENT_DATA", PROJECT_ROOT / "patient_data.csv"
)
ENVIRONMENT_DATA_PATH = _env_path(
    "DIET_PLAN_ENVIRONMENT_DATA", PROJECT_ROOT / "environment_data.csv"
)
FOOD_LABELS_PATH = _env_path("DIET_PLAN_FOOD_LABELS", PROJECT_ROOT / "food_labels.csv")

# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------
HOST = os.environ.get("DIET_PLAN_HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT") or os.environ.get("DIET_PLAN_PORT") or "5052")
MAX_REQUEST_BYTES = 1024 * 1024  # 1 MB is far more than a patient payload

# ---------------------------------------------------------------------------
# Feature contract of the three existing AI Service models (31 columns)
# Mirrors AI Service/diet/app.py exactly.
# ---------------------------------------------------------------------------
NUMERIC_FEATURES_31 = [
    "age", "height_cm", "weight_kg", "bmi",
    "daily_steps", "exercise_hours", "sleep_hours", "water_intake_liters",
    "fasting_glucose", "hba1c",
    "systolic_bp", "diastolic_bp",
    "total_cholesterol", "ldl", "hdl", "triglycerides",
    "daily_calorie_target",
]

CATEGORICAL_FEATURES_31 = [
    "gender",
    "activity_level",
    "diet_preference",
    "diabetes",
    "hypertension",
    "cardiovascular_disease",
    "goal",
]

OPTIONAL_DEFAULTS_31 = {
    "medical_history": "None",
    "symptoms": "None",
    "dietary_restrictions": "None",
    "allergies": "None",
    "preferred_cuisine": "Indian",
    "recommended_food": "None",
    "meal_type": "None",
}

# Feature contract of the 21-column per-food suitability model.
SUITABILITY_FEATURES = [
    "age", "gender", "medical_history", "symptoms", "bmi", "activity_level",
    "allergies", "temperature", "humidity", "season", "location_type",
    "food_name", "category", "calories", "protein", "carbs", "fat", "fiber",
    "sugar", "sodium", "cuisine",
]

# ---------------------------------------------------------------------------
# Input contract
# ---------------------------------------------------------------------------
# Only these have to be supplied. Everything else has a documented default.
REQUIRED_INPUTS = [
    "age",
    "gender",
    "height_cm",
    "weight_kg",
    "activity_level",
    "diet_preference",
    "diabetes",
    "hypertension",
    "cardiovascular_disease",
    "goal",
]

ENUMS = {
    "gender": ("Male", "Female"),
    "activity_level": ("Low", "Moderate", "High"),
    "diet_preference": ("Vegetarian", "Non-Vegetarian", "Vegan"),
    "goal": (
        "Weight_Loss",
        "Weight_Maintenance",
        "Muscle_Gain",
        "Healthy_Lifestyle",
    ),
    "season": ("Summer", "Monsoon", "Winter"),
    "location_type": ("Tropical", "Moderate"),
}

YES_NO_INPUTS = ("diabetes", "hypertension", "cardiovascular_disease")

# Accepted spellings for the enumerated inputs.
VALUE_ALIASES = {
    "gender": {
        "m": "Male", "male": "Male", "man": "Male",
        "f": "Female", "female": "Female", "woman": "Female",
    },
    "activity_level": {
        "low": "Low", "sedentary": "Low", "light": "Low", "inactive": "Low",
        "moderate": "Moderate", "medium": "Moderate", "active": "Moderate",
        "high": "High", "vigorous": "High", "intense": "High", "very active": "High",
    },
    "diet_preference": {
        "vegetarian": "Vegetarian", "veg": "Vegetarian",
        "non-vegetarian": "Non-Vegetarian", "non vegetarian": "Non-Vegetarian",
        "non-veg": "Non-Vegetarian", "nonveg": "Non-Vegetarian",
        "omnivore": "Non-Vegetarian", "mixed": "Non-Vegetarian",
        "vegan": "Vegan", "plant-based": "Vegan", "plant based": "Vegan",
    },
    "goal": {
        "weight_loss": "Weight_Loss", "weight loss": "Weight_Loss",
        "lose weight": "Weight_Loss", "fat loss": "Weight_Loss",
        "weight_maintenance": "Weight_Maintenance",
        "weight maintenance": "Weight_Maintenance", "maintain": "Weight_Maintenance",
        "muscle_gain": "Muscle_Gain", "muscle gain": "Muscle_Gain",
        "gain muscle": "Muscle_Gain", "bulk": "Muscle_Gain",
        "healthy_lifestyle": "Healthy_Lifestyle",
        "healthy lifestyle": "Healthy_Lifestyle", "general health": "Healthy_Lifestyle",
    },
    "season": {
        "summer": "Summer", "monsoon": "Monsoon", "rainy": "Monsoon",
        "winter": "Winter",
    },
    "location_type": {
        "tropical": "Tropical", "hot": "Tropical", "humid": "Tropical",
        "moderate": "Moderate", "temperate": "Moderate",
    },
}

NUMERIC_LIMITS = {
    "age": (1, 120),
    "height_cm": (50, 260),
    "weight_kg": (5, 500),
    "bmi": (5, 100),
    "daily_steps": (0, 100000),
    "exercise_hours": (0, 24),
    "sleep_hours": (0, 24),
    "water_intake_liters": (0, 20),
    "fasting_glucose": (20, 800),
    "hba1c": (2, 20),
    "systolic_bp": (60, 300),
    "diastolic_bp": (30, 200),
    "total_cholesterol": (50, 800),
    "ldl": (10, 600),
    "hdl": (5, 200),
    "triglycerides": (20, 1500),
    "daily_calorie_target": (800, 6000),
    "temperature": (-20, 60),
    "humidity": (0, 100),
}

# Used only when the caller does not supply a value (and no reference row is
# available). Values follow views/doctor/doctor.html.
LAB_DEFAULTS = {
    "fasting_glucose": 100.0,
    "hba1c": 5.4,
    "systolic_bp": 120.0,
    "diastolic_bp": 80.0,
    "total_cholesterol": 180.0,
    "ldl": 100.0,
    "hdl": 45.0,
    "triglycerides": 120.0,
}

LIFESTYLE_DEFAULTS = {
    "daily_steps": 7000.0,
    "sleep_hours": 7.0,
    "water_intake_liters": 2.5,
}

EXERCISE_BY_ACTIVITY = {"Low": 0.5, "Moderate": 1.0, "High": 1.5}
CALORIE_FACTOR = {"Low": 1.375, "Moderate": 1.55, "High": 1.725}

ENVIRONMENT_DEFAULTS = {
    "temperature": 30.0,
    "humidity": 60.0,
    "season": "Summer",
    "location_type": "Moderate",
}

# ---------------------------------------------------------------------------
# Meal plan structure
# ---------------------------------------------------------------------------
SLOTS = ("breakfast", "morning_snack", "lunch", "evening_snack", "dinner")

SLOT_LABELS = {
    "breakfast": "Breakfast",
    "morning_snack": "Morning Snack",
    "lunch": "Lunch",
    "evening_snack": "Evening Snack",
    "dinner": "Dinner",
}

DAY_NAMES = (
    "Monday", "Tuesday", "Wednesday", "Thursday",
    "Friday", "Saturday", "Sunday",
)

# A slot is built from one catalogue item per role. Roles map to the
# `category` column of food_data.csv.
SLOT_TEMPLATE = {
    "breakfast": ("breakfast_base", "protein", "fruit"),
    "morning_snack": ("fruit", "snack"),
    "lunch": ("lunch_base", "protein", "vegetable"),
    "evening_snack": ("snack", "fruit"),
    "dinner": ("dinner_base", "protein", "vegetable"),
}

CATEGORY_TO_ROLE = {
    "Breakfast": "breakfast_base",
    "Lunch": "lunch_base",
    "Dinner": "dinner_base",
    "Protein": "protein",
    "Fruit": "fruit",
    "Vegetable": "vegetable",
    "Snack": "snack",
    # Drink / Dessert are intentionally unsupported for a clinical plan.
}

REQUIRED_ROLES = ("breakfast_base", "lunch_base", "dinner_base")

SLOT_CALORIE_SHARE = {
    "breakfast": 0.25,
    "morning_snack": 0.10,
    "lunch": 0.30,
    "evening_snack": 0.10,
    "dinner": 0.25,
}

ROLE_WEIGHTS = {
    "breakfast": {"breakfast_base": 0.55, "protein": 0.25, "fruit": 0.20},
    "morning_snack": {"fruit": 0.60, "snack": 0.40},
    "lunch": {"lunch_base": 0.40, "protein": 0.35, "vegetable": 0.25},
    "evening_snack": {"snack": 0.60, "fruit": 0.40},
    "dinner": {"dinner_base": 0.40, "protein": 0.35, "vegetable": 0.25},
}

# At breakfast only these protein items are culturally appropriate. If neither
# is allowed, the protein role is skipped for that day.
BREAKFAST_PROTEIN_PREFERRED = ("Boiled Egg", "Paneer")

MIN_SERVING_G = 15
MAX_SERVING_G = 300
SERVING_STEP_G = 5

FOOD_DATA_COLUMNS = [
    "food_id", "food_name", "category", "calories", "protein", "carbs",
    "fat", "fiber", "sugar", "sodium", "cuisine",
]

FOOD_NUMERIC_COLUMNS = [
    "calories", "protein", "carbs", "fat", "fiber", "sugar", "sodium",
]

# Foods excluded from a clinical plan regardless of model output. These are
# negative examples in the training data, not treatment options.
JUNK_FOOD_IDS = {
    "F023",  # Fried Chips
    "F024",  # Sugary Soft Drink
    "F025",  # Cake
    "F026",  # Fried Chicken
}

# Tags used for diet-preference and allergy filtering.
FOOD_TAGS = {
    "F005": {"egg"},
    "F017": {"gluten"},
    "F018": {"chicken"},
    "F019": {"fish"},
    "F021": {"milk"},
    "F022": {"nuts"},
    "F026": {"chicken"},
    "F027": {"milk"},
}

ANIMAL_TAGS = {"egg", "chicken", "fish", "milk"}
VEGETARIAN_BLOCKED_TAGS = {"egg", "chicken", "fish"}

ALLERGY_TAG_SYNONYMS = {
    "egg": "egg", "eggs": "egg",
    "milk": "milk", "dairy": "milk", "lactose": "milk",
    "curd": "milk", "paneer": "milk", "cheese": "milk",
    "nut": "nuts", "nuts": "nuts", "peanut": "nuts", "peanuts": "nuts",
    "tree nut": "nuts", "tree nuts": "nuts", "almond": "nuts", "cashew": "nuts",
    "fish": "fish", "seafood": "fish",
    "chicken": "chicken",
    "gluten": "gluten", "wheat": "gluten",
}

# Food-level sodium/sugar/carb thresholds used for soft scoring and for the
# patient's dietary_restrictions field.
LOW_SODIUM_MAX_MG = 300
LOW_SUGAR_MAX_G = 10
LOW_CARB_MAX_G = 25

# Single-category vocabularies understood by the 21-feature model. Free-text
# clinical values are mapped onto these (unknown values are ignored by the
# model's OneHotEncoder).
MEDICAL_HISTORY_PATTERNS = (
    ("prediabet", "Prediabetes"),
    ("diabet", "Diabetes"),
    ("hypertens", "Hypertension"),
    ("cholesterol", "High Cholesterol"),
    ("obes", "Obesity"),
)

SYMPTOM_PATTERNS = (
    ("thirst", "Thirst"),
    ("fatigue", "Fatigue"),
    ("tired", "Fatigue"),
    ("dizz", "Dizziness"),
    ("gidd", "Dizziness"),
    ("headache", "Headache"),
    ("bloat", "Bloating"),
)

SUITABILITY_ALLERGY_ORDER = ("egg", "milk", "nuts")

# Model keys used internally.
MODEL_KEYS = ("diet", "food", "meal", "suitability")
