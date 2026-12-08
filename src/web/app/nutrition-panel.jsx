"use client"

import { useEffect, useRef, useState } from "react"
import DiaryStorageControls from "./diary-storage-controls"

const errors = { 422: "Check the selected portions and recipe yields." }
const quantityPattern = "[0-9]{1,6}([.][0-9]{1,6})?"
const nutrientNames = {
  energy_kcal: "Energy", protein_g: "Protein", carbohydrate_g: "Carbohydrate", fat_g: "Fat",
  fiber_g: "Fiber", sodium_mg: "Sodium", iron_mg: "Iron", calcium_mg: "Calcium",
}

function PortionForm({ id, catalog, recipes = [], onAdd, pending }) {
  function submit(event) {
    event.preventDefault()
    const form = event.currentTarget
    const fields = new FormData(form)
    const [kind, source] = fields.get("source").split(":")
    onAdd({ [kind]: source, amount: fields.get("amount"), unit: fields.get("unit"), portion_kind: fields.get("kind") })
  }

  return (
    <form onSubmit={submit}>
      <label htmlFor={`${id}-source`}>Food{recipes.length > 0 && " or recipe"}</label>
      <select id={`${id}-source`} name="source" required>
        {catalog.map((food) => <option key={food.id} value={`food_id:${food.id}`}>{food.name} ({food.serving_g} g per serving)</option>)}
        {recipes.map((recipe) => <option key={recipe.id} value={`recipe_id:${recipe.id}`}>{recipe.id} (recipe)</option>)}
      </select>
      <label htmlFor={`${id}-amount`}>Amount</label>
      <input id={`${id}-amount`} name="amount" inputMode="decimal" pattern={quantityPattern} defaultValue="1" required />
      <label htmlFor={`${id}-unit`}>Unit</label>
      <select id={`${id}-unit`} name="unit" defaultValue="serving">
        <option value="g">Grams</option><option value="kg">Kilograms</option><option value="serving">Servings</option>
      </select>
      <label htmlFor={`${id}-kind`}>Portion basis</label>
      <select id={`${id}-kind`} name="kind">
        <option value="unspecified">Unspecified</option><option value="measured">Measured</option><option value="estimated">Estimated</option>
      </select>
      <button type="submit" disabled={pending || !catalog.length}>{id === "diary" ? "Add portion" : "Add ingredient"}</button>
    </form>
  )
}

function PortionList({ portions, foodNames, onRemove, pending }) {
  return (
    <ul>
      {portions.map(({ key, portion }) => (
        <li key={key}>
          {foodNames[portion.food_id] ?? portion.recipe_id} · {portion.amount} {portion.unit} ({portion.portion_kind})
          {" "}<button type="button" aria-label={`Remove ${foodNames[portion.food_id] ?? portion.recipe_id} portion`} disabled={pending} onClick={() => onRemove(key)}>Remove</button>
        </li>
      ))}
    </ul>
  )
}

export default function NutritionPanel({ token, request, entries, setEntries }) {
  const [catalog, setCatalog] = useState(null)
  const [ingredients, setIngredients] = useState([])
  const [recipes, setRecipes] = useState([])
  const [day, setDay] = useState(() => {
    const now = new Date()
    return new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 10)
  })
  const [result, setResult] = useState(null)
  const [calculatedEntries, setCalculatedEntries] = useState(null)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState("")
  const nextKey = useRef(0)

  useEffect(() => {
    const controller = new AbortController()
    request(token, "/v1/nutrition/catalog", { signal: controller.signal })
      .then((response) => response.json())
      .then((data) => { if (!controller.signal.aborted) setCatalog(data) })
      .catch((failure) => { if (!controller.signal.aborted) setError(failure.message) })
    return () => controller.abort()
  }, [token, request])

  function addPortion(setPortions, portion) {
    const key = nextKey.current++
    setResult(null)
    setPortions((previous) => [...previous, { key, portion }])
  }

  function removePortion(setPortions, key) {
    setResult(null)
    setPortions((previous) => previous.filter((entry) => entry.key !== key))
  }

  function saveRecipe(event) {
    event.preventDefault()
    const fields = new FormData(event.currentTarget)
    const id = fields.get("id").trim()
    const yield_g = fields.get("mass").trim()
    const yield_servings = fields.get("servings").trim()
    if (!/^[a-z][a-z0-9-]{0,47}$/.test(id) || recipes.some((recipe) => recipe.id === id) || (!yield_g && !yield_servings)) {
      setError("Enter a unique recipe ID with lowercase letters, digits or hyphens, plus an explicit yield.")
      return
    }
    const recipe = { id, ingredients: ingredients.map(({ portion }) => portion) }
    if (yield_g) recipe.yield_g = yield_g
    if (yield_servings) recipe.yield_servings = yield_servings
    setRecipes([...recipes, recipe])
    setIngredients([])
    setResult(null)
    setError("")
    event.currentTarget.reset()
  }

  async function calculate() {
    setPending(true)
    setResult(null)
    setError("")
    try {
      const response = await request(token, "/v1/nutrition/diary", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ synthetic: true, entries: entries.map(({ portion }) => portion), recipes }),
      }, errors)
      setResult(await response.json())
      setCalculatedEntries(entries)
    } catch (failure) {
      setError(failure.message)
    } finally {
      setPending(false)
    }
  }

  const foodNames = Object.fromEntries((catalog ?? []).map(({ id, name }) => [id, name]))
  const draft = { day, recipes, entries: entries.map(({ portion }) => portion) }

  function loadDiary(snapshot) {
    const restored = snapshot.entries.map((portion) => ({ key: nextKey.current++, portion }))
    setEntries(restored)
    setIngredients([])
    setRecipes(snapshot.recipes)
    setDay(snapshot.day)
    setResult(snapshot.calculation)
    setCalculatedEntries(restored)
  }

  function newDiary() {
    setEntries([])
    setRecipes([])
    setIngredients([])
    setResult(null)
    setError("")
  }

  return (
    <div className="workspace">
      <DiaryStorageControls token={token} request={request} draft={draft} busy={pending} onDay={setDay} onLoad={loadDiary} onNew={newDiary} />
      {error && <p className="error" role="alert">{error}</p>}
      {catalog ? (
        <>
          <section className="panel capture-panel" aria-labelledby="nutrition-diary-title">
            <h2 id="nutrition-diary-title">Synthetic food diary</h2>
            <div className="capture-forms">
              <PortionForm id="diary" catalog={catalog} recipes={recipes} onAdd={(portion) => addPortion(setEntries, portion)} pending={pending || entries.length >= 100} />
              <div>
                <h3>Diary portions</h3>
                {entries.length === 0 ? <p className="muted">Add a portion to calculate totals.</p> : (
                  <PortionList portions={entries} foodNames={foodNames} onRemove={(key) => removePortion(setEntries, key)} pending={pending} />
                )}
                <button type="button" className="primary" disabled={!entries.length || pending} onClick={calculate}>{pending ? "Calculating…" : "Calculate nutrition totals"}</button>
              </div>
            </div>
            <details className="wearable-provenance">
              <summary>Catalog provenance</summary>
              <ul>{catalog.map((food) => (
                <li key={food.id}>{food.name} · {food.preparation} · {food.provenance.catalog_id} v{food.provenance.version}</li>
              ))}</ul>
            </details>
          </section>
          <section className="panel capture-panel" aria-labelledby="nutrition-recipe-title">
            <h2 id="nutrition-recipe-title">Recipes</h2>
            <div className="capture-forms">
              <PortionForm id="ingredient" catalog={catalog} onAdd={(portion) => addPortion(setIngredients, portion)} pending={pending || ingredients.length >= 32} />
              <form onSubmit={saveRecipe}>
                <label htmlFor="recipe-id">Recipe ID</label>
                <input id="recipe-id" name="id" placeholder="fixture-breakfast" required maxLength={48} />
                <label htmlFor="recipe-mass">Yield in grams</label>
                <input id="recipe-mass" name="mass" inputMode="decimal" pattern={quantityPattern} />
                <label htmlFor="recipe-servings">Yield in servings</label>
                <input id="recipe-servings" name="servings" inputMode="decimal" pattern={quantityPattern} />
                <button type="submit" disabled={!ingredients.length || pending || recipes.length >= 25}>Save recipe</button>
              </form>
            </div>
            {ingredients.length > 0 && <PortionList portions={ingredients} foodNames={foodNames} onRemove={(key) => removePortion(setIngredients, key)} pending={pending} />}
            {recipes.length > 0 && <p>Available recipes: {recipes.map((recipe) => recipe.id).join(", ")}</p>}
          </section>
        </>
      ) : !error && <p role="status">Loading the synthetic food catalog…</p>}
      {result && calculatedEntries === entries && (
        <section className="panel" aria-labelledby="nutrition-totals-title">
          <h2 id="nutrition-totals-title">Nutrition totals</h2>
          <dl className="details-list">
            {Object.entries(result.totals).map(([key, { amount, unit, state }]) => (
              <div key={key}><dt>{nutrientNames[key] ?? key}</dt><dd>{state === "missing" ? "Unavailable" : `${amount} ${unit}`}{state === "partial" && " (partial data)"}</dd></div>
            ))}
          </dl>
        </section>
      )}
    </div>
  )
}
