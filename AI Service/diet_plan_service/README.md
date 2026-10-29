# NALAM AI — Standalone Diet Plan Service

A separate Python/Flask service that turns the project's existing trained diet
models into a **seven-day personalised meal plan**.

It is completely independent of the Node.js backend:

- no Express, no `pg`, no database writes;
- no changes to appointments, prescriptions, pharmacy, laboratory, disease
  prediction or dashboards;
- the models are loaded **read-only** and are never re-trained;
- it runs on its own port (`5052` by default), separate from the existing
  `AI Service/diet/app.py` service on `5051`.

---

## 1. Files reused

All paths are resolved relative to this file (`config.py`), not the shell's
working directory.

| Purpose | Path | Format |
| --- | --- | --- |
| Diet-type classifier (existing workflow) | `AI Service/diet/models/diet_recommendation_model.pkl` | scikit-learn `Pipeline` → `LGBMClassifier`, 31 features |
| Food classifier | `AI Service/diet/models/food_recommendation_model.pkl` | pipeline, 31 features, 15 food classes |
| Meal-type classifier | `AI Service/diet/models/meal_type_model.pkl` | pipeline, 31 features, 4 classes |
| Per-food suitability ranker | `diet_recommendation_model .pkl` (note the **trailing space**) | pipeline, 21 features, classes `0/1/2` |
| Food catalogue | `food_data.csv` | 28 rows × 11 columns, nutrition per 100 g |
| Patient reference | `patient_data.csv` | 200 rows, `P001`…`P200` |
| Environment reference | `environment_data.csv` | 200 rows, keyed by `patient_id` |
| Training labels (optional) | `food_labels.csv` | 5,600 rows; not needed at runtime |

Fallbacks for the suitability model:

1. `diet_recommendation_model .pkl` (with space — currently on disk)
2. `diet_recommendation_model.pkl` (no space)
3. `AI Service/diet/models/diet_recommendation_model.pkl`

The third file is the **31-feature diet-type model**, not the 21-feature
suitability ranker. If the service accidentally picks it, `/health` reports a
clear `missing_or_invalid` entry rather than producing a wrong plan.

Any path can be overridden with environment variables:
`DIET_PLAN_DIET_MODEL`, `DIET_PLAN_FOOD_MODEL`, `DIET_PLAN_MEAL_MODEL`,
`DIET_PLAN_SUITABILITY_MODEL`, `DIET_PLAN_FOOD_DATA`,
`DIET_PLAN_PATIENT_DATA`, `DIET_PLAN_ENVIRONMENT_DATA`,
`DIET_PLAN_FOOD_LABELS`.

### What was *not* found

- There is no pre-existing seven-day plan generator in the repository or in
  git history.
- `generated_7_day_diet_plan.csv` and `food_recommendations.csv` do not exist.
- `diet_recommendation.csv` is a flat **training** dataset (10,000 patients,
  one predicted diet/food/meal per row), not a weekly plan.

The seven-day layer in this service is therefore new code built on top of the
existing model outputs and the existing `food_data.csv` catalogue. The two
existing model workflows (the 31-feature trio and the 21-feature per-food
ranker) are reused unchanged.

---

## 2. How a plan is generated

1. **Inputs** are validated and normalised. Missing optional values are filled
   from the doctor-dashboard defaults or, when an explicit `patient_ref` such
   as `"P001"` is supplied, from `patient_data.csv` / `environment_data.csv`.
2. The existing **31-feature trio** predicts:
   - `recommended_diet` (`Balanced`, `Low_Sodium`, `Low_Carb`,
     `Calorie_Controlled`, `Low_Carb_Low_Sodium`),
   - `recommended_food`,
   - `meal_type`.
3. Every catalogue food is scored with the **21-feature suitability model**
   for that patient + environment. The score is
   `0.6 × expected_class + 0.4 × P(class ≥ 1)`, plus nutrition alignment
   bonuses for the predicted diet type, diabetes, hypertension, CVD and the
   patient's dietary restrictions.
4. Hard filters remove:
   - junk/negative-example foods (`Fried Chips`, `Sugary Soft Drink`, `Cake`,
     `Fried Chicken`);
   - animal products for `Vegan`;
   - egg/chicken/fish for `Vegetarian`;
   - foods matching recorded allergies (`Egg`, `Milk`/dairy, `Nuts`,
     `Fish`, `Chicken`, `Gluten`).
5. Five slots are filled for each of seven days:
   `breakfast`, `morning_snack`, `lunch`, `evening_snack`, `dinner`.
   Each slot uses a template of catalogue roles (base + protein + fruit/
   vegetable/snack). The model's `recommended_food` receives a score bonus.
6. A deterministic rotation (seeded from the patient inputs) spreads foods
   across the week. The same patient always gets the same plan.
7. Portions are sized against `daily_calorie_target` (Mifflin–St Jeor when not
   supplied) using slot calorie shares (25 / 10 / 30 / 10 / 25 %), then scaled
   to converge on the target. Per-item servings are capped at 300 g.

Nutrition values in `food_data.csv` are treated as **per 100 g**, so
`serving_g / 100 × value` gives the item's contribution.

---

## 3. Run

```powershell
# From the project root
pip install -r "AI Service/diet_plan_service/requirements.txt"
python "AI Service/diet_plan_service/app.py"
```

Default bind: `http://127.0.0.1:5052` (loopback only). Override with
`DIET_PLAN_HOST` / `DIET_PLAN_PORT`.

Start-up prints every missing or unusable asset. The process still starts so
`/health` can explain the problem, but `/predict-plan` returns HTTP 503 until
the files are fixed.

---

## 4. Endpoints

### `GET /health`

Reports service status, exact model paths, CSV row counts, library versions and
any missing assets. `status` is `ok` or `degraded`.

### `GET /foods[?category=Fruit]`

Returns the loaded catalogue with nutrition values (per 100 g).

### `GET /food-info?name=Oats`

Returns `{ success, found, food }`. This is the endpoint the doctor dashboard
already tries to call as `/api/diet/food-info`; the Node router does **not**
currently implement it, so this service exposes the same shape for future use.

### `POST /predict-plan`

`Content-Type: application/json`. Returns the complete seven-day plan.

Required fields (10):

```json
{
  "age": 48,
  "gender": "Male",
  "height_cm": 170,
  "weight_kg": 80,
  "activity_level": "Low",
  "diet_preference": "Non-Vegetarian",
  "diabetes": "No",
  "hypertension": "No",
  "cardiovascular_disease": "No",
  "goal": "Weight_Loss"
}
```

Optional fields (defaults in brackets):

- `bmi` — computed from height/weight
- `daily_calorie_target` — Mifflin–St Jeor with activity factor and goal
  adjustment, clamped to `1200…6000`
- `daily_steps` (7000), `exercise_hours` (0.5/1.0/1.5 by activity),
  `sleep_hours` (7), `water_intake_liters` (2.5)
- `fasting_glucose` (100), `hba1c` (5.4), `systolic_bp` (120),
  `diastolic_bp` (80), `total_cholesterol` (180), `ldl` (100), `hdl` (45),
  `triglycerides` (120)
- `medical_history`, `symptoms`, `allergies`, `dietary_restrictions`,
  `preferred_cuisine` (`Indian`)
- `temperature`, `humidity`, `season` (`Summer`/`Monsoon`/`Winter`),
  `location_type` (`Tropical`/`Moderate`)
- `patient_ref` — explicit reference row such as `"P001"`. A numeric database
  id is deliberately **not** mapped to a `P###` row, to avoid mixing patients.

Example:

```powershell
$body = @{
  patient_ref = "P001"; age = 48; gender = "Male"
  height_cm = 170; weight_kg = 80
  activity_level = "Low"; diet_preference = "Non-Vegetarian"
  diabetes = "No"; hypertension = "No"; cardiovascular_disease = "No"
  goal = "Weight_Loss"; allergies = "Egg"
} | ConvertTo-Json

Invoke-RestMethod -Method Post -Uri http://127.0.0.1:5052/predict-plan `
  -ContentType application/json -Body $body
```

Response shape:

```json
{
  "success": true,
  "patient": { "...": "..." },
  "environment": { "...": "..." },
  "model_prediction": {
    "recommended_diet": { "value": "Balanced", "confidence": 0.53, "top_3": [] },
    "recommended_food": { "value": "Oats", "confidence": 0.23, "top_3": [] },
    "meal_type": { "value": "Lunch", "confidence": 0.34, "top_3": [] }
  },
  "plan": {
    "days": [
      {
        "day": 1,
        "day_name": "Monday",
        "meals": [
          {
            "slot": "breakfast",
            "slot_label": "Breakfast",
            "items": [
              {
                "food_id": "F001",
                "food_name": "Oats",
                "category": "Breakfast",
                "role": "breakfast_base",
                "serving_g": 60,
                "calories": 233,
                "protein_g": 10.1,
                "carbs_g": 39.8,
                "fat_g": 4.1,
                "fiber_g": 6.4,
                "sugar_g": 0.5,
                "sodium_mg": 1,
                "suitability_class": 1,
                "suitability_score": 1.0
              }
            ],
            "totals": { "...": "..." }
          }
        ],
        "totals": { "...": "..." },
        "target_calories": 1738,
        "difference_calories": -11,
        "adherence_pct": 99.4
      }
    ],
    "week_totals": { "...": "..." },
    "daily_average": { "...": "..." },
    "average_adherence_pct": 99.1
  },
  "excluded_foods": [],
  "warnings": []
}
```

All seven days are always present, each with all five slots. A slot can contain
fewer items when restrictions remove candidates (for example a vegan breakfast
has no egg/paneer protein).

### `POST /predict-plan?format=csv`

Same input, returns `text/csv` as a download named
`generated_7_day_diet_plan.csv`.

---

## 5. Error responses

| HTTP | `error` | Meaning |
| --- | --- | --- |
| 400 | `INVALID_JSON` | Body is not valid JSON |
| 413 | `PAYLOAD_TOO_LARGE` | Body over 1 MB |
| 415 | `UNSUPPORTED_MEDIA_TYPE` | Missing `application/json` |
| 422 | `INPUT_VALIDATION` | Missing/invalid fields; `details` lists each one |
| 422 | `PLAN_NOT_POSSIBLE` | Catalogue/restrictions make a complete plan impossible |
| 503 | `MISSING_ASSETS` | Model/CSV missing or unusable; `missing_files` lists paths |
| 500 | `INTERNAL_ERROR` | Unexpected failure (details are logged, not returned) |

Example missing-input response:

```json
{
  "success": false,
  "error": "INPUT_VALIDATION",
  "message": "The request is missing required fields or contains invalid values.",
  "details": ["'age' is required.", "'goal' is required."]
}
```

---

## 6. Model notes and limitations

- **scikit-learn version:** the `.pkl` files were serialized with
  scikit-learn `1.9.0`. This environment runs `1.7.2`; loading and prediction
  work (the 21-feature model agrees with `food_labels.csv` on 99.6 % of rows).
  The service reports a single concise warning. Install `scikit-learn==1.9.0`
  for bit-identical probabilities.
- **Filename quirk:** the newest model is stored as
  `diet_recommendation_model .pkl` (space before `.pkl`). Windows tolerates
  this; Linux/containers may not. Renaming it is a deployment decision — this
  service does not rename anything.
- **Catalogue size:** `food_data.csv` has 28 foods, 4 fruits and only 2 lunch
  bases, so some repetition across seven days is unavoidable. The service
  rotates foods per slot and reports limited-variety warnings.
- **Single-category vocabulary:** the 21-feature model knows one
  `medical_history`, one `symptom` and one `allergy` value. Free text is mapped
  onto `Diabetes | Hypertension | High Cholesterol | Obesity | Prediabetes`,
  `Thirst | Fatigue | Dizziness | Headache | Bloating`, and
  `Egg | Milk | Nuts`. Allergy filtering uses the full parsed list, even though
  the model itself can only consume one.
- **Environment:** when no `environment_data.csv` row matches and no values are
  supplied, `Summer / Moderate / 30 °C / 60 %` is used and a warning is
  returned.
- **No clinical authority:** the plan is a recommendation only. It does not
  replace doctor review, and it is not written to `diet_recommendations` or any
  other table.

---

## 7. Integration point (not wired yet)

The Node backend already has `utils/dietAiService.js` and
`routes/dietRoutes.js` pointed at port `5051`. To use this service later, a
separate Node client can call `POST /predict-plan` on port `5052`; no existing
route, dashboard or database schema needs to change for this service to run.
That wiring is intentionally left out of this task.

Suggested future flow:

1. Doctor clicks **Generate Diet Recommendation** in the consultation view.
2. Backend calls `POST /predict-plan` with the consultation payload.
3. Doctor reviews the seven days and verifies.
4. Only then is a summary written to `diet_recommendations`, preserving the
   existing `PENDING → VERIFIED/REJECTED` workflow.
