# Internal notes - Kroger produce waste (not for client)
Author: Priya Raman, Techjays Solutions Lead
Date: 2026-09-22

After reading Marcus's requirements and a short call with him:
- The 15-minute shelf-sensor data is the strongest signal in the plan, but I doubt it exists.
- Marcus could not name the sensor vendor or which stores have sensors installed.
- When I asked who owns the data lake, he said he would find out.
- I suspect someone confused the sensors with a refrigeration temperature pilot.
- StockView shrink data sounded real; he described the daily export format in detail.
- Plan: build the first model on shrink, delivery timestamps and weather only.
- Do not promise sensor-based features in the proposal until we see a sample file.
- Marcus mentioned the pilot may expand to 60 stores if early results look good.
- Next step: ask for a data sample and an owner name for each source.
