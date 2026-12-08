# Synthetic nutrition workspace

Open **Diary** in the owner workspace. The synthetic catalog identifies its version,
serving mass and preparation. Enter grams, kilograms or servings and record the
portion basis. Recipes require an explicit yield by mass, servings or both.

The authenticated catalog and calculation routes operate on supplied synthetic
data. Calculations use decimal quantities and return nutrient amounts with known,
partial or missing states. Unknown values remain unknown. The current diary is
session-scoped. Locking or reloading the workspace clears entered portions and recipes.

**Capture** opens a separate review workflow. Barcode candidates come from the same
synthetic catalog. Photo and voice fixtures use metadata IDs and require manual food
selection. Confirmed foods can be added to the diary or marked as session favorites.
Confirmed drinks stay in the session hydration log with the original quantity and
normalized milliliters. Locking or reloading clears the session log and favorites.
