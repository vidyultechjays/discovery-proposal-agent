# Nordstrom Store Associate Clienteling App - Requirements v0.3
Owner: Marcus Delgado, Digital Product
Date: 2026-10-05

## Purpose
A mobile app that lets store associates view customer purchase history and send personalized style recommendations.

## Data Residency
- All customer data must be stored and processed in US regions only.
- Backups and logs containing customer data must also stay in the US.
- Analytics vendors may not receive data outside the US.

## PII
- Customer name, email, phone and purchase history are classed as PII.
- PII must be encrypted at rest and in transit.
- Associates see only the customers assigned to their store.
- Full card numbers must never be stored in the app.
- PII must be purged from logs within 30 days.

## Accessibility
- The app must conform to WCAG 2.1 AA.
- Full support for VoiceOver and TalkBack is required.
- Text must scale to at least 200% without loss of function.

## Timeline
- Pilot in 12 stores, target launch in Q2 2027.
