# Capture page (SPEC §4.2) — design notes

- One big **Photo** button, several photos per receipt allowed (long tickets), offline queue.
- Then one question, three buttons: **Company card · My own money · Not paid yet**.
- **Fuel tickets: "Which car?"** (Antoine, 9 Dec 2026). The company has two vehicles with
  different fuel VAT recovery: the utility vehicle (100 %, preselected) and the tourism car
  (80 %). The preselected car is the sender's usual car (crew 2 usually takes the
  tourism car, Antoine the utility vehicle; later from CPN Travels per mission). The list comes from the settings file (`vehicles`: name, plate, kind, share),
  never from the code. The answer is stored with the document and beats any plate read on
  the ticket. Documents arriving by email ask the question on the review screen when the
  ticket shows no plate.
