"""
Generate mock Indian medical documents as images, for demoing the real
(Gemini) extraction path and the document-gate cases without using any real
patient data.

Produces into ./mock_documents/:
    rx_clean.png         a legible prescription (Rajesh Kumar)
    bill_clean.png       a matching hospital bill
    rx_wrong.png         a second prescription (for the TC001 wrong-doc demo)
    bill_blurry.png      a Gaussian-blurred bill (for the TC002 unreadable demo)
    bill_other.png       a bill for a DIFFERENT patient (for the TC003 mismatch demo)

Run:  python -m tools.make_mocks
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

OUT = Path(__file__).resolve().parent.parent / "mock_documents"
OUT.mkdir(exist_ok=True)

W, H = 760, 1000


def _font(size: int, bold: bool = False):
    # Fall back to PIL default if no truetype is available in the environment.
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold
        else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for c in candidates:
        try:
            return ImageFont.truetype(c, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _canvas() -> tuple[Image.Image, ImageDraw.ImageDraw]:
    img = Image.new("RGB", (W, H), "white")
    return img, ImageDraw.Draw(img)


def _line(d, y, x0=40, x1=W - 40, color="#cccccc"):
    d.line([(x0, y), (x1, y)], fill=color, width=1)


def prescription(path: Path, patient: str):
    img, d = _canvas()
    d.rectangle([20, 20, W - 20, H - 20], outline="#888", width=2)
    d.text((40, 40), "Dr. Arun Sharma, MBBS, MD (Internal Medicine)", font=_font(22, True), fill="black")
    d.text((40, 72), "Reg. No: KA/45678/2015", font=_font(16), fill="#333")
    d.text((40, 96), "City Medical Centre, 12 MG Road, Bengaluru", font=_font(16), fill="#333")
    _line(d, 130)
    d.text((40, 145), f"Patient: {patient}", font=_font(18), fill="black")
    d.text((480, 145), "Date: 01-Nov-2024", font=_font(18), fill="black")
    d.text((40, 175), "Age: 39 years    Gender: M", font=_font(16), fill="#333")
    d.text((40, 205), "Chief Complaint: Fever since 3 days, body ache", font=_font(16), fill="#333")
    _line(d, 240)
    d.text((40, 255), "Diagnosis: Viral Fever", font=_font(18, True), fill="black")
    d.text((40, 300), "Rx:", font=_font(18, True), fill="black")
    d.text((60, 330), "1. Tab Paracetamol 650mg  —  1-1-1 x 5 days", font=_font(16), fill="#222")
    d.text((60, 358), "2. Tab Vitamin C 500mg   —  0-0-1 x 7 days", font=_font(16), fill="#222")
    d.text((40, 410), "Investigations: CBC, Dengue NS1", font=_font(16), fill="#333")
    d.text((40, 700), "[Doctor's Signature]", font=_font(16), fill="#555")
    d.text((40, 730), "[Registration Stamp]", font=_font(16), fill="#555")
    img.save(path)


def hospital_bill(path: Path, patient: str, blur: bool = False):
    img, d = _canvas()
    d.rectangle([20, 20, W - 20, H - 20], outline="#888", width=2)
    d.text((40, 40), "CITY MEDICAL CENTRE", font=_font(24, True), fill="black")
    d.text((40, 76), "12 MG Road, Bengaluru – 560001", font=_font(16), fill="#333")
    d.text((40, 100), "GSTIN: 29XXXXX1234X1ZX", font=_font(16), fill="#333")
    _line(d, 140)
    d.text((40, 155), "BILL / RECEIPT", font=_font(18, True), fill="black")
    d.text((40, 185), "Bill No: CMC/2024/08321     Date: 01-Nov-2024", font=_font(16), fill="#333")
    d.text((40, 215), f"Patient Name: {patient}", font=_font(18), fill="black")
    _line(d, 255)
    d.text((40, 275), "DESCRIPTION", font=_font(16, True), fill="black")
    d.text((520, 275), "AMOUNT", font=_font(16, True), fill="black")
    rows = [("Consultation Fee (OPD)", "1000.00"),
            ("CBC (Complete Blood Count)", "300.00"),
            ("Dengue NS1 Antigen Test", "200.00")]
    y = 310
    for desc, amt in rows:
        d.text((40, y), desc, font=_font(16), fill="#222")
        d.text((520, y), amt, font=_font(16), fill="#222")
        y += 32
    _line(d, y + 10)
    d.text((40, y + 25), "Total Amount:", font=_font(18, True), fill="black")
    d.text((520, y + 25), "1500.00", font=_font(18, True), fill="black")
    d.text((40, y + 120), "[Cashier Stamp]", font=_font(16), fill="#555")
    if blur:
        img = img.filter(ImageFilter.GaussianBlur(7))
    img.save(path)


def main():
    prescription(OUT / "rx_clean.png", "Rajesh Kumar")
    prescription(OUT / "rx_wrong.png", "Rajesh Kumar")
    hospital_bill(OUT / "bill_clean.png", "Rajesh Kumar")
    hospital_bill(OUT / "bill_blurry.png", "Rajesh Kumar", blur=True)
    hospital_bill(OUT / "bill_other.png", "Arjun Mehta")
    print(f"Wrote mock documents to {OUT}/")
    for p in sorted(OUT.glob("*.png")):
        print("  ", p.name)


if __name__ == "__main__":
    main()
