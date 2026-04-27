import os
import sys

import requests
import pandas as pd
from dotenv import load_dotenv

load_dotenv()

# ── Configuration ──────────────────────────────────────────────────────────────
RAPIDAPI_KEY  = os.getenv("RAPIDAPI_KEY")
RAPIDAPI_HOST = os.getenv("RAPIDAPI_HOST", "realty-in-us.p.rapidapi.com")
API_URL       = f"https://{RAPIDAPI_HOST}/properties/v3/list"

if not RAPIDAPI_KEY or RAPIDAPI_KEY == "your_rapidapi_key_here":
    sys.exit("ERROR: Set RAPIDAPI_KEY in your .env file before running.")

PAYLOAD = {
    "limit":       200,
    "offset":      0,
    "postal_code": "84404",
    "status":      ["for_sale"],
    "sort":        {"direction": "desc", "field": "list_date"},
}

HEADERS = {
    "x-rapidapi-host": RAPIDAPI_HOST,
    "x-rapidapi-key":  RAPIDAPI_KEY,
    "Content-Type":    "application/json",
}

OUTPUT_FILE = "property_rankings.csv"


# ── API Request ────────────────────────────────────────────────────────────────
def fetch_listings() -> list[dict]:
    masked_key = RAPIDAPI_KEY[:6] + "..." + RAPIDAPI_KEY[-4:] if RAPIDAPI_KEY else "NOT SET"
    print("=" * 65)
    print("REQUEST DEBUG")
    print("=" * 65)
    print(f"  URL    : {API_URL}")
    print(f"  Key    : {masked_key}")
    print(f"  Host   : {RAPIDAPI_HOST}")
    print(f"  Payload: {PAYLOAD}")
    print("=" * 65)

    try:
        response = requests.post(API_URL, json=PAYLOAD, headers=HEADERS, timeout=30)
    except requests.exceptions.ConnectionError as e:
        sys.exit(f"ERROR: Could not connect to API — {e}")
    except requests.exceptions.Timeout:
        sys.exit("ERROR: Request timed out after 30 seconds.")

    print(f"\nRESPONSE DEBUG")
    print(f"  HTTP status : {response.status_code} {response.reason}")
    print(f"  Content-Type: {response.headers.get('Content-Type', 'unknown')}")

    if not response.ok:
        print(f"\n  !! Non-2xx response body (first 500 chars):")
        print(f"  {response.text[:500]}")
        sys.exit(f"ERROR: API returned HTTP {response.status_code}.")

    try:
        data = response.json()
    except ValueError:
        print(f"  !! Response is not valid JSON. Raw body (first 500 chars):")
        print(f"  {response.text[:500]}")
        sys.exit("ERROR: Could not parse API response as JSON.")

    print(f"  Top-level keys in response: {list(data.keys())}")

    home_search = data.get("data", {}).get("home_search")
    if home_search is None:
        print(f"\n  !! 'home_search' key not found. Full response:")
        print(f"  {str(data)[:1000]}")
        sys.exit("ERROR: Unexpected response structure — 'home_search' missing.")

    print(f"  Keys inside 'home_search'  : {list(home_search.keys())}")
    print(f"  total                      : {home_search.get('total', 'N/A')}")
    print(f"  count                      : {home_search.get('count', 'N/A')}")

    results = home_search.get("results", [])

    if not results:
        print("\n  !! 'results' list is empty.")
        print(f"  Raw 'home_search' (first 500 chars): {str(home_search)[:500]}")
    else:
        print(f"  First result keys          : {list(results[0].keys())}")

    print(f"\n  Retrieved {len(results)} listing(s).")
    print("=" * 65 + "\n")
    return results


# ── Data Extraction ────────────────────────────────────────────────────────────
def parse_listing(listing: dict) -> dict | None:
    location    = listing.get("location", {})
    address     = location.get("address", {})
    description = listing.get("description", {})
    estimate    = listing.get("estimate", {})

    list_price = listing.get("list_price")
    sqft       = description.get("sqft")
    lot_sqft   = description.get("lot_sqft")

    # Skip listings that are missing both price and address — unparseable
    if not list_price and not address.get("line"):
        return None

    # Price-per-sqft — guard against missing/zero values
    if list_price and sqft:
        try:
            price_per_sqft = round(list_price / sqft, 2)
        except ZeroDivisionError:
            price_per_sqft = None
    else:
        price_per_sqft = None

    lot_acres = round(lot_sqft / 43560, 4) if lot_sqft else None

    return {
        "Address":         address.get("line"),
        "City":            address.get("city"),
        "Postal_Code":     address.get("postal_code"),
        "Type":            description.get("type"),
        "Beds":            description.get("beds"),
        "Baths":           description.get("baths"),
        "SqFt":            sqft,
        "Lot_SqFt":        lot_sqft,
        "Lot_Size_Acres":  lot_acres,
        "List_Price":      list_price,
        "Estimate":        estimate.get("estimate") if estimate else None,
        "Price_per_SqFt":  price_per_sqft,
        "URL":             listing.get("href"),
    }


# ── Scoring ────────────────────────────────────────────────────────────────────
def calculate_score(row: pd.Series, ppsf_p25: float) -> int:
    """
    Returns a composite score for a single property row.

    Points awarded:
      +10  list_price < estimate  (undervalued vs. Zestimate-style estimate)
      +10  price_per_sqft in bottom 25% of all results  (high efficiency)
      +5   3+ bedrooms
      +5   2+ bathrooms
      +10  lot_sqft > 10,000  (~0.25 acres)
    """
    score = 0

    list_price     = row.get("List_Price")
    estimate       = row.get("Estimate")
    price_per_sqft = row.get("Price_per_SqFt")
    beds           = row.get("Beds")
    baths          = row.get("Baths")
    lot_sqft       = row.get("Lot_SqFt")

    # Skip scoring when essential fields are absent
    if not list_price or not row.get("SqFt"):
        return 0

    # Value: listed below automated estimate
    if list_price and estimate and list_price < estimate:
        score += 10

    # Efficiency: price-per-sqft in the cheapest quartile
    if price_per_sqft is not None and price_per_sqft <= ppsf_p25:
        score += 10

    # Space: bedroom and bathroom thresholds
    if beds and beds >= 3:
        score += 5
    if baths and baths >= 2:
        score += 5

    # Land: generous lot
    if lot_sqft and lot_sqft > 10_000:
        score += 10

    return score


# ── Main Pipeline ──────────────────────────────────────────────────────────────
def main() -> None:
    # 1. Fetch
    results = fetch_listings()
    if not results:
        print("No listings returned — check your API key and payload.")
        return

    # 2. Parse
    rows = [parsed for listing in results if (parsed := parse_listing(listing))]
    df   = pd.DataFrame(rows)
    print(f"  Parsed {len(df)} properties.")

    # 3. Compute the 25th-percentile price-per-sqft across ALL results
    #    (needed before scoring so every row can be judged against the dataset)
    valid_ppsf = df["Price_per_SqFt"].dropna()
    ppsf_p25   = float(valid_ppsf.quantile(0.25)) if not valid_ppsf.empty else float("inf")

    # 4. Score every row
    df["Score"] = df.apply(lambda row: calculate_score(row, ppsf_p25), axis=1)

    # 5. Sort by Score descending, then by List_Price ascending as a tiebreaker
    df.sort_values(by=["Score", "List_Price"], ascending=[False, True], inplace=True)
    df.reset_index(drop=True, inplace=True)

    # 6. Export
    df.to_csv(OUTPUT_FILE, index=False)
    print(f"\nResults saved to '{OUTPUT_FILE}' ({len(df)} properties).")

    # 7. Console summary — top 5 best-value properties
    print("\n" + "=" * 65)
    print("  TOP 5 BEST VALUE PROPERTIES")
    print("=" * 65)

    display_cols = ["Address", "City", "List_Price", "Beds", "Baths",
                    "SqFt", "Price_per_SqFt", "Score"]
    top5 = df[display_cols].head(5)

    for rank, (_, prop) in enumerate(top5.iterrows(), start=1):
        price     = f"${prop['List_Price']:,.0f}" if pd.notna(prop["List_Price"]) else "N/A"
        ppsf      = f"${prop['Price_per_SqFt']:,.2f}/sqft" if pd.notna(prop["Price_per_SqFt"]) else "N/A"
        beds      = int(prop["Beds"])  if pd.notna(prop["Beds"])  else "?"
        baths     = int(prop["Baths"]) if pd.notna(prop["Baths"]) else "?"
        sqft      = f"{int(prop['SqFt']):,}" if pd.notna(prop["SqFt"]) else "N/A"
        address   = prop["Address"] or "N/A"
        city      = prop["City"]    or ""

        print(f"\n  #{rank}  {address}, {city}")
        print(f"      Price : {price}  ({ppsf})")
        print(f"      Specs : {beds} bd / {baths} ba / {sqft} sqft")
        print(f"      Score : {int(prop['Score'])} pts")

    print("\n" + "=" * 65)


if __name__ == "__main__":
    main()
