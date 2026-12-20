
1. Trade Tariff, HS Code & Landed Cost API (Top Pick)

Cross-border e-commerce sellers, freight forwarders, and customs brokers have to classify products and calculate duties on every single shipment.
• The Free Public Data: Government customs tariff schedules (USITC, EU TARIC, UK Trade Tariff, or regional East African Community CET schedules), World Customs Organization (WCO) notes, and public trade rulings (like US CBP CROSS).
• The Data Quality Problem: Raw customs tables are massive, poorly indexed PDFs or dense CSVs full of legal jargon. A messy product title like "men's waterproof breathable nylon windbreaker" cannot be queried directly against government tables.
• Your Value-Add (The API): Expose a /classify-and-duty endpoint. Use an LLM + vector search over the cleaned tariff schedules to map raw product descriptions to exact 6-to-10-digit HS codes, pull the current duty rate, and flag restricted/prohibited rules.
• Why It Sticks: Once an e-commerce store or logistics agency plugs your endpoint into their order-fulfillment workflow, every new SKU or shipment triggers an API call.

build an AI-native "Classification + Live Duty & De Minimis Alert" API backed by daily-updated official tariff feeds. 
duty calculations, tariff classifications, and compliance infrastructure behind international commerce.

return a customs-ready compliance payload that saves the user from manual work and border fines:
• Auto-Rewrite Vague Product Titles. Take messy input ("Wireless ANC earbuds") and automatically output a carrier-compliant customs description ("Cordless active noise-cancelling in-ear headphones with lithium-ion battery") alongside the 6-to-10-digit code.
• Legal Ruling Citations (Audit Defense). Match the product against real US CBP CROSS and EU EBTI rulings via vector search so your JSON response includes the exact legal precedent number justifying the classification.
• Confidence Score + Clarifying Question. If a product is ambiguous (e.g., "Cotton shirt"—men's or women's? knitted or woven?), return a confidence score (0.68) and a ready-to-use clarifying_question field that an AI agent or form can ask the user.
• Prohibited / Restricted & Battery Flags. Automatically flag if the HS chapter triggers lithium battery rules, FDA/USDA clearance, or EU CBAM/anti-dumping duties.
• Webhook Tariff-Change Alerts. Let users subscribe to their saved SKUs; when your daily cron job detects a duty rate change in the HMRC/TARIC/USITC delta feed, fire a webhook alerting them before their next shipment.

For Microsaas (No Code and SMBs)
• CSV Bulk Classifier. Let e-commerce merchants upload a Shopify product export CSV, auto-classify 1,000 SKUs in 30 seconds, review low-confidence rows in a clean table, and download the customs-ready CSV.
• SKU Watchlist Dashboard. Track duty changes across the US, UK, and EU for their catalog.
