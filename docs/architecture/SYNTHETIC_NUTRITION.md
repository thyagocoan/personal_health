# Synthetic nutrition workspace

Open **Diary** in the owner workspace. The synthetic catalog identifies its version,
serving mass and preparation. Enter grams, kilograms or servings and record the
portion basis. Recipes require an explicit yield by mass, servings or both.

The authenticated catalog and calculation routes operate on supplied synthetic
data. Calculations use decimal quantities and return nutrient amounts with known,
partial or missing states. Unknown values remain unknown. A dated diary can be saved
and reopened by ID. Each revision contains the original portions and recipes and the
server-verified calculation with the exact catalog version. Locking or reloading
clears unsaved inputs.

**Capture** opens a separate review workflow. Barcode candidates come from the same
synthetic catalog. Photo and voice fixtures use metadata IDs and require manual food
selection. Confirmed foods can be added to the diary or marked as session favorites.
Explicit confirmation saves a dated revision with the original quantity and
normalized milliliters. Open saved captures to retrieve previous entries and favorites.
The ambiguous photo and voice fixtures return alternatives for manual review.

The fixture planner uses versioned food costs and ingredient metadata. Unknown
ingredients or constraints fail closed, and a known or possible allergen or a
budget overrun blocks the proposed plan. Supplement logs are saved separately.
A simulated reviewer record never represents clinical clearance.
