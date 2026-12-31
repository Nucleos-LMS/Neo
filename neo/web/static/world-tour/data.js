// NEUTRAL SAMPLE DATA for the world-tour globe engine. A real tour replaces
// this file (in its own app) with its stops, legs and photos.
//
// Stop fields: name, place, flag, dates, coords [lon, lat], tz (IANA zone, for
// the live clock), mode ("plane" | "sail"), arriveBy, zoom, blurb, facts[],
// photos[] ("img/…" paths), ours[] (the travellers' own photos), cities[]
// (towns, each with its own card). Legs: { mode: "fly"|"ferry"|"sail",
// toStop, pts: [[lon, lat], …], label, note }. Patches: hi-res satellite
// images draped over the globe ({ file, bbox: [w, s, e, n], layer }).
window.TOUR_META = {
  pageTitle: "Sample Tour",
  title: "Sample Tour",
  subtitle: "A neutral example route · 3 stops",
};

window.TOUR_STOPS = [
  {
    name: "Lisbon", place: "Portugal · the start", flag: "📍",
    dates: "Day 1", coords: [-9.14, 38.72], tz: "Europe/Lisbon",
    mode: "plane", zoom: 120,
    blurb: "An example first stop. Replace this data file with your own trip.",
    facts: ["🗺 Each stop's card shows its facts, photos and how you got there."],
  },
  {
    name: "Cape Town", place: "South Africa · the middle", flag: "📍",
    dates: "Day 5", coords: [18.42, -33.92], tz: "Africa/Johannesburg",
    mode: "plane", zoom: 120,
    blurb: "An example second stop.",
    facts: ["🕒 The clock on the card is the live local time at the stop."],
  },
  {
    name: "Auckland", place: "New Zealand · the end", flag: "📍",
    dates: "Day 9", coords: [174.76, -36.85], tz: "Pacific/Auckland",
    mode: "plane", zoom: 120,
    blurb: "An example last stop.",
    facts: ["▶ The play button walks the stops in order."],
  },
];

window.TOUR_LEGS = [
  { mode: "fly", toStop: 1, pts: [[-9.14, 38.72], [18.42, -33.92]],
    label: "Lisbon → Cape Town", note: "example leg" },
  { mode: "fly", toStop: 2, pts: [[18.42, -33.92], [174.76, -36.85]],
    label: "Cape Town → Auckland", note: "example leg" },
];

window.TOUR_PATCHES = [];
