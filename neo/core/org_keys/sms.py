"""Org facts for "Text Neo" (A2P 10DLC registration).

US carriers only deliver application texts from a 10-digit number whose
BRAND (the legal business) and CAMPAIGN (what the texts are for) are
registered with The Campaign Registry. These keys are the business facts the
registration needs. Every one defaults to "" -- a deployment's own facts are
deployment data, never code -- and Settings -> Phone -> Text messaging asks
only for whichever are still empty (the legal name itself is
``org_legal_name``). The EIN is never guessed: it comes from here or from the
one field the super admin types.
"""

KEYS = {
    "sms_number": (str, "", "E.164 number Neo texts from/receives texts on. "
                   "Empty = voice_from_number / TWILIO_PHONE_NUMBER.", True),
    "sms_brand_dba": (str, "", "Brand name the business texts under (DBA). "
                      "Empty = org_name.", True),
    "sms_ein": (str, "", "US EIN (Tax ID) for A2P brand registration.", True),
    "sms_business_phone": (str, "", "Business phone for A2P registration (E.164 "
                           "or US 10-digit).", True),
    "sms_address_street": (str, "", "Business street address (line 1 + suite).", True),
    "sms_address_city": (str, "", "Business address city.", True),
    "sms_address_region": (str, "", "Business address state (2 letters).", True),
    "sms_address_postal": (str, "", "Business address ZIP code.", True),
    "sms_website": (str, "", "Public business website for A2P registration.", True),
    "sms_industry": (str, "", "Twilio business_industry for the brand "
                     "(e.g. TECHNOLOGY, EDUCATION). Empty = TECHNOLOGY.", True),
    "sms_contact_title": (str, "", "Authorized representative's job title.", True),
    "sms_contact_phone": (str, "", "Authorized representative's phone (E.164).", True),
}
