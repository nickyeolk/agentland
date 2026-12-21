"""The simulated company: products, customers, plants, suppliers and their fixed parameters.

The company is built deterministically from a config name, so every case shares the same business
and only the case seed (noise) and the injected interventions differ.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

FAMILIES = ["Beverages", "Snacks", "HomeCare", "PersonalCare"]
REGIONS = ["NORTH", "SOUTH", "WEST"]
PLANTS = ["PLT-A", "PLT-B"]
SUPPLIERS = ["SUP-A", "SUP-B", "SUP-C", "SUP-D", "SUP-E"]
WEEKS_PER_YEAR = 52


@dataclass(frozen=True)
class Company:
    name: str
    products: list[str]
    product_family: np.ndarray  # [P] family index
    price: np.ndarray  # [P] revenue per unit
    unit_cost: np.ndarray  # [P]
    customers: list[str]
    customer_region: np.ndarray  # [K] region index
    customer_segment: list[str]  # key account / regional / distributor
    base_demand: np.ndarray  # [K, P] mean weekly units at week 0
    family_trend: np.ndarray  # [F] yearly growth rate
    family_season_amp: np.ndarray  # [F]
    family_season_phase: np.ndarray  # [F] in weeks
    lines: list[str]
    line_plant: np.ndarray  # [L] plant index
    line_capacity: np.ndarray  # [L] units per week at full availability
    line_hours: np.ndarray  # [L] nominal hours per week
    product_line: np.ndarray  # [P] line index
    components: list[str]
    component_supplier: np.ndarray  # [C] supplier index
    supplier_lead: np.ndarray  # [S] true lead time in weeks
    bom: np.ndarray  # [P, C] units of component per unit of product
    lane_transit: np.ndarray  # [plant, region] weeks
    safety_weeks: np.ndarray  # [P] master data: weeks of DC cover targeted
    component_safety_weeks: float
    moq: np.ndarray  # [C] minimum order quantity
    promo_calendar: list[dict]  # communicated promotions (known to planning)

    # -- convenience ---------------------------------------------------------------------------
    @property
    def P(self) -> int:
        return len(self.products)

    @property
    def K(self) -> int:
        return len(self.customers)

    @property
    def R(self) -> int:
        return len(REGIONS)

    @property
    def C(self) -> int:
        return len(self.components)

    @property
    def L(self) -> int:
        return len(self.lines)

    def product_plant(self) -> np.ndarray:
        return self.line_plant[self.product_line]

    def region_matrix(self) -> np.ndarray:
        """[K, R] one-hot mapping of customers to regions."""
        m = np.zeros((self.K, self.R))
        m[np.arange(self.K), self.customer_region] = 1.0
        return m

    def season(self, weeks: np.ndarray) -> np.ndarray:
        """[len(weeks), F] multiplicative seasonality, known to planners."""
        w = np.asarray(weeks, dtype=float)[:, None]
        return 1.0 + self.family_season_amp[None, :] * np.sin(
            2 * np.pi * (w - self.family_season_phase[None, :]) / WEEKS_PER_YEAR
        )

    def trend(self, weeks: np.ndarray) -> np.ndarray:
        """[len(weeks), F] multiplicative trend."""
        w = np.asarray(weeks, dtype=float)[:, None]
        return (1.0 + self.family_trend[None, :]) ** (w / WEEKS_PER_YEAR)


def build_company(name: str = "company_v1") -> Company:
    if name != "company_v1":
        raise ValueError(f"unknown company config {name!r}")
    rng = np.random.default_rng(20261220)

    n_per_family = 5
    P = len(FAMILIES) * n_per_family
    products = [f"P{i + 1:02d}" for i in range(P)]
    product_family = np.repeat(np.arange(len(FAMILIES)), n_per_family)
    price = np.round(rng.uniform(4, 30, P), 2)
    unit_cost = np.round(price * rng.uniform(0.45, 0.7, P), 2)

    # 10 customers per region: 1 key account, 4 regional chains, 5 distributors
    customers, customer_region, segments = [], [], []
    for r, region in enumerate(REGIONS):
        for j in range(10):
            customers.append(f"{region[0]}-C{j + 1:02d}")
            customer_region.append(r)
            segments.append("key_account" if j == 0 else "regional_chain" if j < 5 else "distributor")
    K = len(customers)
    customer_region = np.array(customer_region)

    size = np.array([{"key_account": 8.0, "regional_chain": 2.5, "distributor": 1.0}[s] for s in segments])
    base_demand = np.zeros((K, P))
    for k in range(K):
        n_products = 20 if segments[k] == "key_account" else rng.integers(8, 15)
        chosen = rng.choice(P, size=n_products, replace=False)
        base_demand[k, chosen] = size[k] * rng.uniform(20, 60, n_products)
    base_demand = np.round(base_demand, 1)

    family_trend = np.array([0.04, 0.02, 0.03, 0.05])
    family_season_amp = np.array([0.25, 0.10, 0.08, 0.12])
    family_season_phase = np.array([13.0, 40.0, 5.0, 26.0])

    # lines: PLT-A has 3 lines, PLT-B has 2
    lines = ["A1", "A2", "A3", "B1", "B2"]
    line_plant = np.array([0, 0, 0, 1, 1])
    # family -> line(s): Beverages A1, Snacks A2, HomeCare B1, PersonalCare split A3 / B2
    product_line = np.empty(P, dtype=int)
    for p in range(P):
        f = product_family[p]
        product_line[p] = {0: 0, 1: 1, 2: 3}.get(f, 2 if p % 2 == 0 else 4)
    total = base_demand.sum(axis=0) * 1.12  # peak-ish demand incl. trend
    peak_season = 1 + family_season_amp[product_family]
    line_capacity = np.zeros(len(lines))
    for p in range(P):
        line_capacity[product_line[p]] += total[p] * peak_season[p]
    line_capacity = np.round(line_capacity / 0.92, 0)  # ~85-90% utilisation at the seasonal peak
    line_hours = np.array([120.0, 120.0, 100.0, 120.0, 100.0])

    # components: one family base per family (C01-C04), shared packaging/chemicals (C05-C10)
    components = [f"C{i + 1:02d}" for i in range(10)]
    component_supplier = np.array([0, 1, 2, 3, 4, 0, 1, 2, 3, 4])
    supplier_lead = np.array([3, 4, 2, 5, 3])
    bom = np.zeros((P, len(components)))
    for p in range(P):
        bom[p, product_family[p]] = 1.0
        shared = rng.choice(np.arange(4, 10), size=2, replace=False)
        bom[p, shared] = rng.choice([1.0, 2.0], size=2)

    lane_transit = np.array([[1, 2, 2], [2, 1, 1]])  # PLT-A near NORTH; PLT-B serves SOUTH/WEST
    safety_weeks = np.full(P, 0.5)
    moq = np.round(np.full(len(components), 500.0), 0)

    promo_calendar = []
    for year_start in (0, 52):
        for f in range(len(FAMILIES)):
            for r in range(len(REGIONS)):
                wk = int(year_start + rng.integers(4, 48))
                promo_calendar.append({"start_week": wk, "weeks": 2, "family": f, "region": r, "uplift": 0.30})

    return Company(
        name=name,
        products=products,
        product_family=product_family,
        price=price,
        unit_cost=unit_cost,
        customers=customers,
        customer_region=customer_region,
        customer_segment=segments,
        base_demand=base_demand,
        family_trend=family_trend,
        family_season_amp=family_season_amp,
        family_season_phase=family_season_phase,
        lines=lines,
        line_plant=line_plant,
        line_capacity=line_capacity,
        line_hours=line_hours,
        product_line=product_line,
        components=components,
        component_supplier=component_supplier,
        supplier_lead=supplier_lead,
        bom=bom,
        lane_transit=lane_transit,
        safety_weeks=safety_weeks,
        component_safety_weeks=2.0,
        moq=moq,
        promo_calendar=promo_calendar,
    )
