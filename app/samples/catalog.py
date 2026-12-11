"""Catalog of seeded buyers, fictional suppliers across 10 states, and line items."""

import random
from decimal import Decimal

from app.gst.gstin import generate_fake_gstin
from app.samples.models import SyntheticBuyer, SyntheticSupplier

SEEDED_BUYERS: tuple[SyntheticBuyer, ...] = (
    SyntheticBuyer(
        slug="navrang-textiles",
        name="Navrang Textiles Pvt Ltd",
        gstin="24AABCT1234F1ZW",
        state_code="24",
        address="Plot 42, GIDC Apparel Park, Naroda, Ahmedabad, Gujarat 382330",
    ),
    SyntheticBuyer(
        slug="sahyadri-precision",
        name="Sahyadri Precision Engineering LLP",
        gstin="27AAACM3025E1ZZ",
        state_code="27",
        address="Sector 7, MIDC Bhosari Industrial Area, Pune, Maharashtra 411026",
    ),
    SyntheticBuyer(
        slug="kaveri-cloud",
        name="Kaveri Cloud Components Pvt Ltd",
        gstin="29AABCK5123D1ZV",
        state_code="29",
        address="48, Outer Ring Road, Bellandur, Bengaluru, Karnataka 560103",
    ),
)

_SUPPLIER_TEMPLATES: tuple[tuple[str, str, str], ...] = (
    # Gujarat (24) - 4 suppliers
    ("Sabarmati Industrial Polymers", "24", "Phase II, Vatva GIDC, Ahmedabad, Gujarat 382445"),
    ("Surat Loom & Yarn Exports", "24", "18 Ring Road, Textile Market, Surat, Gujarat 395002"),
    ("Kutch Packaging Solutions", "24", "Plot 114, Gandhidham Industrial Estate, Gujarat 370201"),
    ("Vapi Chemical Formulations", "24", "220 GIDC Phase III, Vapi, Gujarat 396195"),
    # Maharashtra (27) - 4 suppliers
    ("Konkan Fasteners & Alloys", "27", "W-19 MIDC Chakan, Pune, Maharashtra 410501"),
    ("Deccan Tooling & Dies Pvt Ltd", "27", "Plot 88, Waluj MIDC, Aurangabad, Maharashtra 431136"),
    ("Western Freight & Logistics", "27", "305 Andheri Kurla Road, Mumbai, Maharashtra 400059"),
    ("Thane Microelectronics LLP", "27", "A-14 Wagle Industrial Estate, Thane, Maharashtra 400604"),
    # Karnataka (29) - 4 suppliers
    ("Malnad Precision Castings", "29", "Plot 31, Peenya Phase II, Bengaluru, Karnataka 560058"),
    ("Mysuru Circuit Systems", "29", "12 Hebbal Industrial Area, Mysuru, Karnataka 570016"),
    ("Bengaluru Cloud Advisory LLP", "29", "74 MG Road, Ashok Nagar, Bengaluru, Karnataka 560001"),
    ("Hubli Corrugated Cartons", "29", "9 Tarihal Industrial Estate, Hubballi, Karnataka 580026"),
    # Delhi (07) - 2 suppliers
    ("Yamuna Office Automation", "07", "B-24 Okhla Industrial Area Phase I, New Delhi 110020"),
    ("Indraprastha Paper & Print", "07", "412 Patparganj Industrial Area, Delhi 110092"),
    # Tamil Nadu (33) - 2 suppliers
    (
        "Coimbatore Spindle Works",
        "33",
        "56 Avinashi Road, Peelamedu, Coimbatore, Tamil Nadu 641004",
    ),
    ("Coromandel Bearings & Seals", "33", "Plot 19, Ambattur Estate, Chennai, Tamil Nadu 600058"),
    # Telangana (36) - 2 suppliers
    (
        "Hyderabad Enterprise Software",
        "36",
        "Tower B, Madhapur HITEC City, Hyderabad, Telangana 500081",
    ),
    ("Secunderabad Electricals", "36", "145 Jeedimetla IDA, Hyderabad, Telangana 500055"),
    # West Bengal (19) - 2 suppliers
    ("Hooghly Jute & Twine Mills", "19", "28 Strand Road, BBD Bagh, Kolkata, West Bengal 700001"),
    ("Durgapur Steel Fabrication", "19", "Plot 7, Angadpur Industrial Zone, Durgapur, WB 713215"),
    # Haryana (06) - 2 suppliers
    (
        "Gurugram Logistics Tech LLP",
        "06",
        "Plot 52, Udyog Vihar Phase IV, Gurugram, Haryana 122015",
    ),
    ("Faridabad Sheet Metal Works", "06", "108 Sector 24 NIT, Faridabad, Haryana 121005"),
    # Rajasthan (08) - 2 suppliers
    ("Jaipur Dyes & Pigments", "08", "G-44 Vishwakarma Industrial Area, Jaipur, Rajasthan 302013"),
    ("Udaipur Mineral Additives", "08", "17 Madri Industrial Area, Udaipur, Rajasthan 313003"),
    # Uttar Pradesh (09) - 1 supplier (total 25 across 10 states)
    ("Noida Embedded Hardware Pvt Ltd", "09", "C-88 Sector 63, Noida, Uttar Pradesh 201301"),
)

# Tuple fields: (description, hsn_sac, unit, min_rate, max_rate, gst_rate)
ITEM_CATALOG: tuple[tuple[str, str, str, int, int, Decimal], ...] = (
    # 18% GST items (majority)
    ("CNC Machined Steel Flange", "7307", "NOS", 350, 1450, Decimal("18.00")),
    ("Polyester Sewing Thread Cone 4000m", "5401", "BOX", 480, 1200, Decimal("18.00")),
    ("Industrial Servo Drive Module", "8504", "NOS", 4500, 16500, Decimal("18.00")),
    ("Cloud Infrastructure Support Retainer", "998314", "HRS", 1800, 4200, Decimal("18.00")),
    ("Corrugated 5-Ply Shipping Cartons", "4819", "NOS", 45, 160, Decimal("18.00")),
    ("High-Tensile Hex Bolt M12 Pack", "7318", "BOX", 650, 1950, Decimal("18.00")),
    ("Enterprise Firewall Annual License", "997331", "NOS", 8500, 24000, Decimal("18.00")),
    ("Hydraulic Seal Kit Nitrile", "4016", "SET", 720, 2800, Decimal("18.00")),
    ("Precision Ball Bearing 6205-2RS", "8482", "NOS", 260, 890, Decimal("18.00")),
    ("Copper Busbar Tinned 10mm", "7407", "KG", 880, 1450, Decimal("18.00")),
    ("ERP Implementation Consulting", "998313", "HRS", 2200, 5000, Decimal("18.00")),
    ("LED High-Bay Luminaire 150W", "9405", "NOS", 2800, 6200, Decimal("18.00")),
    # 5% GST items
    ("Combed Cotton Yarn 40s Ne", "5205", "KG", 260, 420, Decimal("5.00")),
    ("Grey Woven Cotton Fabric 60-inch", "5208", "MTR", 110, 240, Decimal("5.00")),
    ("Natural Indigo Textile Dye Paste", "3203", "KG", 540, 1180, Decimal("5.00")),
    ("Freight Transport Service (GTA)", "996511", "SET", 3200, 9500, Decimal("5.00")),
    ("Raw Jute Packaging Twine", "5307", "KG", 140, 290, Decimal("5.00")),
    # 0% GST items (exempt / zero-rated supplies)
    ("Raw Uncarded Cotton Bales", "5201", "KG", 170, 260, Decimal("0.00")),
    ("Printed Technical Training Manuals", "4901", "NOS", 180, 480, Decimal("0.00")),
    # 40% GST items (sin/luxury/rationalized upper slab)
    ("Imported Sparkling Beverage Cases", "2202", "BOX", 1400, 3200, Decimal("40.00")),
    ("Specialty Acoustic Panelling Kit", "3921", "SET", 4200, 9800, Decimal("40.00")),
)


def build_supplier_pool(rng: random.Random) -> list[SyntheticSupplier]:
    """Generate the deterministic pool of 25 fictional suppliers across 10 states."""
    suppliers: list[SyntheticSupplier] = []
    for name, state_code, address in _SUPPLIER_TEMPLATES:
        suppliers.append(
            SyntheticSupplier(
                name=name,
                gstin=generate_fake_gstin(state_code, rng),
                state_code=state_code,
                address=address,
            )
        )
    return suppliers
