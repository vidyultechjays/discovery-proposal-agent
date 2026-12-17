# Fresh Produce Waste Forecasting Agent - Requirements v1
Author: Marcus Delgado, Director of Fresh Merchandising Analytics
Date: 2026-09-14

## Goal
Build an AI agent that forecasts fresh-produce waste by store and by item so category managers can adjust orders.

## Scope
- Pilot covers 40 stores in the Cincinnati division.
- Pilot categories are leafy greens, berries and bananas.
- Forecast horizon is 7 days, refreshed every morning before 6 AM.

## Data
- Daily shrink records come from the store inventory system, which we call StockView.
- Supplier delivery timestamps are available through the SupplierLink feed.
- Store-level shelf-sensor readings are collected every 15 minutes and stored in the data lake.
- Weather data will come from a public weather API.

## Success criteria
- Reduce pilot-category waste by 12 percent within two quarters.
- Forecast error under 15 percent MAPE at store-item level.

## Constraints
- Budget for the pilot is $180,000.
- Target go-live is 2027-02-01.
- Output must appear inside the existing ordering dashboard used by category managers.
