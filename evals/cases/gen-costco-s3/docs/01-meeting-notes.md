# Returns Agent Discovery Call - Notes
Date: 2026-10-06
Attendees: Dana Whitfield (Member Services Ops Manager, Costco), Marcus Oyelaran (Digital Product Lead, Costco), Priya Raman (Techjays)

## Goal
- Build a chat agent that answers member questions about returns.
- Target is to reduce call volume to the member services line.

## Decisions
- Agent will explain the return policy by merchandise category.
- Agent will look up an order by membership number and item number.
- Agent may issue refunds itself for items under $150 with a valid receipt on file.
- Anything over $150 gets handed off to a human representative.

## Other points
- Dana wants the pilot limited to the warehouse-pickup and online-order channels.
- Marcus said the policy text lives in an internal wiki and changes a few times a year.
- Pilot target: go live by 2027-01-25.
- Success measure discussed: fewer than 20% of chats escalate to a human.

## Actions
- Marcus to send wiki export of return policy.
- Priya to draft architecture outline.
