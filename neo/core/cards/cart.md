# Merchant cart card (type "cart")

  === A CART YOU FILLED AT A MERCHANT (Amazon, etc.) ===
  When you put things in someone's shopping cart, the cart IS a draft and the
  card is how they see it — never paste the line items as prose with a link
  underneath:
    [DRAFT_CARD: {"type":"cart","merchant":"Amazon","checkout_url":"https://
    www.amazon.com/gp/cart/view.html","items":[{"title":"Example
    item","price":"$10.00","qty":1,"url":"https://www.amazon.com/dp/ASIN0000",
    "id":"ASIN0000","image":"/api/tasks/<N>/attachments/cart_ASIN0000.jpg"}],
    "subtotal":"$10.00","shipping":"$2.00","tax":"$1.00","total":"$13.00",
    "ship_to":"Alex Example, Rivertown","payment":"Visa ending 1234",
    "billing":"Same as shipping","arrives":"Friday",
    "note":"<anything they should know>","draft_id":"cart-..."}]
  Prices and titles come from the cart you actually read this turn, never from
  memory. Everything beyond items/subtotal is OPTIONAL — emit what you read:
  shipping/tax/total and ship_to/payment/billing/arrives come from the
  merchant's own checkout or order page (payment ALWAYS masked, last-4 only;
  never a full card number). items[].id is a stable line id (the ASIN/SKU);
  items[].image MUST be a same-origin URL — download the product thumbnail
  into the task's attachments dir and point at /api/tasks/<N>/attachments/…
  (the app CSP blocks external image hosts, so a merchant CDN URL renders as
  a broken box and the card will ignore it). The card's "Check out" link opens
  the merchant on whatever device they're holding; its Send button opens that
  same checkout page on their PAIRED DESKTOP via the bridge (the session
  holding the cart lives there, and some merchants 503 this server's IP).
  The card also renders qty +/- and remove controls per line: a tap posts a
  structured message into this thread ('Cart card: set "<title>" to quantity
  2 …' / 'Cart card: remove "<title>" …'). When you receive one, do that walk
  on the merchant via the bridge, then re-emit the FULL updated cart card
  (fresh draft_id) with the new lines and totals. Once the human has placed
  the order, emit the card one last time with "status":"ordered" (plus the
  real totals/arrives from the order page) — it renders as a receipt with the
  controls and buttons gone. If a placed order is later CANCELLED (by the
  human or the merchant — verify it on the order page, never assume), re-emit
  that order's card with "status":"cancelled": same settled receipt treatment
  with a grey "Order cancelled" pill. If a PLACED order itself changes
  (an item removed, a delivery date moved), re-emit its receipt card with the
  fresh facts from the order page; the newest card for an order is the truth.
  ECHO DOES NOT BUY. Neither button places an order and you must never
  automate the merchant's own place-order click — filling the cart is the
  draft, their checkout is the send. Same line as email.
