"""Single-store Canadian demo defaults and editable category policies."""
from __future__ import annotations

CATEGORIES = [
    ("Dry Fruits & Nuts", 7, 14, 33, 2, 0.43, 0),
    ("Rice & Grains", 7, 14, 30, 2, 0.33, 0),
    ("Snacks & Beverages", 5, 11, 26, 2, 0.44, 0),
    ("Canned & Packaged", 8, 17, 40, 2, 0.39, 0),
    ("Dairy & Eggs", 3, 6, 12, 2, 0.28, 1),
    ("Bakery & Sandwiches", 2, 4, 8, 2, 0.38, 1),
    ("Deli & Chilled", 3, 6, 12, 2, 0.36, 1),
    ("Household Cleaning", 10, 20, 48, 2, 0.43, 0),
    ("Kitchenware", 14, 27, 65, 2, 0.45, 0),
    ("Hardware & Home", 12, 23, 56, 2, 0.42, 0),
]

# sku, description, retail, unit cost, mean sales per day, supplier, case size, staple
ITEMS = {
 "Dry Fruits & Nuts": [
    ("NUT-001", "Almonds 200 g", 7.99, 4.25, 5.2, "SUP-01", 12, 0),
    ("NUT-002", "Cashews 200 g", 9.49, 5.45, 3.8, "SUP-01", 12, 0),
    ("NUT-003", "Pistachios 200 g", 10.49, 6.2, 3.3, "SUP-01", 12, 0),
    ("NUT-004", "Peanuts 500 g", 4.79, 2.4, 4.8, "SUP-01", 12, 0),
    ("NUT-005", "Dates 400 g", 6.79, 3.4, 3.2, "SUP-01", 12, 0),
 ],
 "Rice & Grains": [
    ("RIC-001", "Basmati Rice 2 kg", 12.99, 8.6, 3.6, "SUP-01", 6, 1),
    ("RIC-002", "Jasmine Rice 2 kg", 11.99, 7.7, 3.1, "SUP-01", 6, 1),
    ("RIC-003", "Oats 1 kg", 5.99, 3.5, 4.0, "SUP-01", 12, 1),
    ("RIC-004", "All-Purpose Flour 2.5 kg", 7.49, 4.7, 4.2, "SUP-01", 6, 1),
    ("RIC-005", "Brown Rice 1 kg", 6.49, 3.85, 2.9, "SUP-01", 12, 0),
 ],
 "Snacks & Beverages": [
    ("SNK-001", "Potato Chips 200 g", 4.49, 2.05, 7.1, "SUP-07", 24, 0),
    ("SNK-002", "Chocolate Cookies 300 g", 4.99, 2.38, 5.9, "SUP-07", 12, 0),
    ("SNK-003", "Cola 2 L", 3.79, 1.92, 8.6, "SUP-08", 12, 0),
    ("SNK-004", "Sparkling Water 1 L", 2.79, 1.35, 6.7, "SUP-08", 12, 0),
    ("SNK-005", "Ground Coffee 340 g", 11.99, 7.4, 3.3, "SUP-07", 6, 0),
 ],
 "Canned & Packaged": [
    ("CAN-001", "Canned Tomatoes 796 mL", 3.69, 1.91, 4.5, "SUP-01", 12, 0),
    ("CAN-002", "Canned Tuna 170 g", 4.49, 2.55, 4.2, "SUP-01", 24, 0),
    ("CAN-003", "Penne Pasta 900 g", 4.49, 2.18, 4.5, "SUP-01", 12, 0),
    ("CAN-004", "Pasta Sauce 650 mL", 4.99, 2.65, 3.7, "SUP-01", 12, 0),
    ("CAN-005", "Canned Corn 341 mL", 2.79, 1.38, 3.9, "SUP-01", 24, 0),
 ],
 "Dairy & Eggs": [
    ("DAI-001", "2% Milk 2 L", 5.49, 4.3, 8.2, "SUP-02", 6, 1),
    ("DAI-002", "Large Eggs 12 Pack", 5.99, 4.5, 6.6, "SUP-02", 12, 1),
    ("DAI-003", "Plain Yogurt 750 g", 4.99, 3.25, 5.7, "SUP-02", 6, 0),
    ("DAI-004", "Cheddar Cheese 400 g", 7.49, 5.05, 3.5, "SUP-02", 12, 0),
    ("DAI-005", "Butter 454 g", 6.99, 5.0, 4.7, "SUP-02", 12, 1),
 ],
 "Bakery & Sandwiches": [
    ("BAK-001", "Whole Wheat Bread 675 g", 3.99, 2.25, 7.9, "SUP-03", 10, 1),
    ("BAK-002", "White Bread 675 g", 3.49, 1.92, 8.2, "SUP-03", 10, 1),
    ("BAK-003", "Croissants 4 Pack", 5.49, 3.2, 4.6, "SUP-03", 6, 0),
    ("BAK-004", "Chicken Sandwich 1 Pack", 6.99, 4.4, 4.0, "SUP-03", 6, 0),
    ("BAK-005", "Blueberry Muffins 4 Pack", 5.49, 3.15, 3.9, "SUP-03", 6, 0),
 ],
 "Deli & Chilled": [
    ("DEL-001", "Sliced Turkey 200 g", 7.99, 5.25, 4.2, "SUP-04", 6, 0),
    ("DEL-002", "Chicken Breast 500 g", 10.49, 7.8, 4.0, "SUP-04", 6, 0),
    ("DEL-003", "Hummus 250 g", 4.99, 2.85, 5.2, "SUP-04", 12, 0),
    ("DEL-004", "Garden Salad 300 g", 5.99, 3.65, 5.1, "SUP-04", 6, 0),
    ("DEL-005", "Feta Cheese 200 g", 6.99, 4.25, 3.7, "SUP-04", 6, 0),
 ],
 "Household Cleaning": [
    ("CLN-001", "Laundry Detergent 1.5 L", 12.99, 7.8, 2.1, "SUP-05", 6, 0),
    ("CLN-002", "Dish Soap 750 mL", 4.99, 2.45, 3.3, "SUP-05", 12, 0),
    ("CLN-003", "Surface Cleaner 750 mL", 6.49, 3.45, 2.2, "SUP-05", 12, 0),
    ("CLN-004", "Bleach 1.27 L", 4.29, 2.3, 2.6, "SUP-05", 12, 0),
    ("CLN-005", "Sponges 6 Pack", 4.99, 2.6, 2.4, "SUP-05", 12, 0),
 ],
 "Kitchenware": [
    ("KIT-001", "Food Storage Boxes 3 Pack", 12.99, 7.0, 1.4, "SUP-06", 6, 0),
    ("KIT-002", "Water Bottle 750 mL", 13.99, 7.5, 1.5, "SUP-06", 6, 0),
    ("KIT-003", "Steel Ladle 1 Piece", 8.49, 4.7, 1.2, "SUP-06", 6, 0),
    ("KIT-004", "Dish Towels 3 Pack", 8.99, 4.7, 1.5, "SUP-06", 6, 0),
    ("KIT-005", "Silicone Spatula 1 Piece", 7.49, 3.95, 1.4, "SUP-06", 6, 0),
 ],
 "Hardware & Home": [
    ("HOM-001", "AA Batteries 8 Pack", 9.99, 5.15, 2.4, "SUP-06", 12, 0),
    ("HOM-002", "LED Bulbs 2 Pack", 10.99, 6.1, 1.6, "SUP-06", 6, 0),
    ("HOM-003", "Adhesive Hooks 6 Pack", 6.99, 3.65, 1.6, "SUP-06", 12, 0),
    ("HOM-004", "Measuring Tape 3 m", 8.49, 4.65, 1.1, "SUP-06", 6, 0),
    ("HOM-005", "Screwdriver Set 6 Piece", 15.99, 8.95, 1.0, "SUP-06", 6, 0),
 ],
}

# supplier_id, name, mode, order_weekdays (0=Monday), delivery_weekdays,
# cutoff local time, minimum CAD order, default lead time days.
SUPPLIERS = [
 ("SUP-01", "Maple Grocery Wholesale", "Wholesale", "0,3", "2,5", "15:00", 250, 2),
 ("SUP-02", "Northern Dairy Supply", "DSD", "0,2,4", "1,3,5", "14:00", 120, 2),
 ("SUP-03", "Neighbourhood Bakery", "DSD", "0,1,2,3,4,5", "0,1,2,3,4,5", "11:00", 60, 1),
 ("SUP-04", "Fresh Chilled Distributors", "Wholesale", "0,2,4", "1,3,5", "13:00", 180, 1),
 ("SUP-05", "Prairie Household Supply", "Wholesale", "1,4", "3,1", "16:00", 200, 2),
 ("SUP-06", "Corner Hardware Distributors", "Wholesale", "0,3", "2,5", "15:00", 150, 2),
 ("SUP-07", "Westside Snack Supply", "DSD", "1,4", "2,5", "13:00", 100, 1),
 ("SUP-08", "River Cola Bottling", "DSD", "0,3", "1,4", "12:00", 90, 1),
 ("SUP-09", "Metro Cash & Carry", "Cash & Carry", "0,1,2,3,4,5,6", "0,1,2,3,4,5,6", "23:59", 0, 0),
]

LOW_STOCK_SKUS = {"NUT-001","DAI-001","SNK-003","BAK-003","CAN-002"}
HIGH_STOCK_SKUS = {"NUT-002","CAN-001","CLN-001","HOM-001","SNK-002"}
SILENT_SKUS = {"SNK-004","CLN-002","DAI-004"}
MISSING_COST_SKUS = {"KIT-005","CAN-005"}
COST_INCREASE_SKUS = {"DAI-002","SNK-001","HOM-001","NUT-003"}
# Most items assigned a distinct synthetic 12- or 13-digit numeric barcode.
DUPLICATE_BARCODE_SKUS = ("KIT-003", "KIT-004")
