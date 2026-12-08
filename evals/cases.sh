#!/usr/bin/env bash
# Regenerates the generated eval cases (evals/cases/). Needs subAPI (or another endpoint in .env).
# All companies are real public companies that are not Techjays clients; people and conversations are fictional.
set -u
gen() { uv run python -m discovery gen --company "$1" --seed "$2" --scenario "$3" || echo "FAILED: $1 s$2"; }

gen "Chewy" 1 "Meeting notes plus a follow-up email where the client changes the launch date and adds a requirement; the goal is an AI assistant for pet-pharmacy refill questions."
gen "Lululemon" 1 "Call transcript only: the client wants an AI tool that helps store staff answer product questions; one key requirement stays vague."
gen "Best Buy" 1 "Meeting notes plus an internal Techjays note: automate warranty claim triage; the two documents disagree on whether claims data may leave the client's cloud."
gen "Wayfair" 1 "Requirements document plus a client email: an agent that fixes supplier catalog data quality; the email expands scope from text attributes to product images."
gen "Crocs" 1 "Very thin bundle: a few lines of notes about 'doing something with AI in wholesale', no clear goal or owner."
gen "Hasbro" 1 "Deck outline plus meeting notes: an AI assistant for retail partners placing orders; the deck says the pilot starts in the US, the notes say Europe first."
gen "Ulta Beauty" 1 "Meeting notes plus a requirements document: an assistant that summarizes customer reviews for merchandisers, with data retention constraints."
gen "Dick's Sporting Goods" 1 "Call transcript plus a follow-up email: automating store inventory recounts; the client corrects the number of stores in the email."
gen "Best Buy" 2 "Thin bundle: only a short client email asking for 'an agent for our marketplace sellers', with one or two concrete facts."
gen "Ulta Beauty" 2 "Notes from two meetings a week apart (two documents): an AI agent for salon appointment rebooking; the client contradicts themselves on whether the agent may text customers directly."

# Week 2: aimed at the failure categories (missed next steps, changed positions, thin input).
gen "Etsy" 2 "Call transcript plus a follow-up email: an AI assistant for sellers' listing photos; the transcript ends with agreed next steps and dates (a short line), and the email changes who owns the project."
gen "Chewy" 2 "Meeting notes plus requirements: autoship reminder agent; the requirements restate the number of customers in the pilot differently from the notes, and the later document settles it."
gen "Lululemon" 2 "Very thin bundle: one short email asking for 'something with AI for our membership program', one concrete fact, a follow-up date."
gen "Hasbro" 2 "Two meeting notes a week apart: an agent that drafts retail partner sell-in summaries; the launch month changes between the meetings and one agreed next step is a single short line."
