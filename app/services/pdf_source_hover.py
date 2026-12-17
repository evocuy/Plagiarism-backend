"""Compact source labels for the built-in Chrome and Edge PDF readers."""

import pymupdf


def _label_options(labels):
    for count in range(min(3, len(labels)), 0, -1):
        lines = list(labels[:count])
        if count < len(labels):
            lines[-1] += f" +{len(labels) - count}"
        for size in (7.5, 6):
            width = 6 + max(pymupdf.get_text_length(line, fontsize=size) for line in lines)
            height = 2.25 + size + 1.125 * (count - 1) * size
            yield lines, size, width, height


def source_label_layout(bounds, rect, labels, occupied, anchors):
    """Find a margin shared by the printed label and the hover appearance."""
    center_y = (rect.y0 + rect.y1) / 2
    neighbors = [center for other, center in anchors if not rect.intersects(other)]
    left, right = bounds.x0 + 3, bounds.x1 - 3
    row_height = min((abs(center.y - center_y) for center in neighbors
                      if center.y < rect.y0 or center.y > rect.y1), default=bounds.height)
    fallback = None
    for lines, size, width, height in _label_options(labels):
        if height > max(row_height, rect.height):
            continue
        y = min(max(center_y - height / 2, bounds.y0), bounds.y1 - height)
        for x0, x1 in ((max(right - width, rect.x1 + 1), right),
                       (left, min(left + width, rect.x0 - 1))):
            # A narrow margin can still show the complete code, chapter and
            # page with slightly condensed text on hover. Never squeeze print.
            condensed = x1 - x0 < width - 0.01
            if condensed and (size > 6 or x1 - x0 - 6 < 0.70 * (width - 6)):
                continue
            box = pymupdf.Rect(x0, y, x1, y + height)
            if not bounds.contains(box):
                continue
            # A widget responds across its entire rectangle. Route two
            # different passages on the same line to opposite margins.
            trigger = rect | box
            if any(trigger.contains(point) for point in neighbors):
                continue
            if not condensed and not any(box.intersects(b) for b in occupied):
                return box, lines, size, True
            if fallback is None:
                fallback = box, lines, size, False

    # On crowded pages show the label only during hover. For a full-width
    # passage, keep the temporary note above or below the text itself.
    if fallback:
        return fallback
    for lines, size, width, height in _label_options(labels):
        x = min(max(bounds.x0, rect.x0), bounds.x1 - width)
        for y in (rect.y1 + 1, rect.y0 - height - 1):
            box = pymupdf.Rect(x, y, x + width, y + height)
            if bounds.contains(box) and not any((rect | box).contains(point) for point in neighbors):
                return box, lines, size, False
    return None


def add_source_hover(page, rect, box, lines, size, labels):
    """Use PDF button appearances only. No JavaScript, links or submit action."""
    doc = page.parent
    area = rect | box
    widget = pymupdf.Widget()
    widget.rect = area
    widget.field_name = f"source_{page.xref}_{doc.xref_length()}"
    widget.field_label = "\n".join(labels)
    widget.field_type = pymupdf.PDF_WIDGET_TYPE_BUTTON
    widget.field_flags = pymupdf.PDF_BTN_FIELD_IS_PUSHBUTTON | pymupdf.PDF_FIELD_IS_NO_EXPORT
    widget.border_width = 0
    ref = page.add_widget(widget).xref

    # PyMuPDF supplies a transparent normal appearance and a spare pressed
    # appearance with Helvetica. Repurpose the latter for rollover only.
    normal = doc.xref_get_key(ref, "AP/N")[1]
    active = doc.xref_get_key(ref, "AP/D")[1]
    x, y = box.x0 - area.x0, area.y1 - box.y1  # PDF coordinates start at bottom left.
    text_width = max(pymupdf.get_text_length(line, fontsize=size) for line in lines)
    scale = min(100, 100 * (box.width - 6) / text_width)
    commands = [
        "q 0.05 0.23 0.34 rg",
        f"{x:.2f} {y:.2f} {box.width:.2f} {box.height:.2f} re f",
        f"1 1 1 rg BT /Helv {size} Tf {scale:.2f} Tz {1.125 * size} TL",
        f"{x + 3:.2f} {y + box.height - size - 1:.2f} Td",
    ]
    commands.extend(f"{pymupdf.get_pdf_str(line)} Tj T*" for line in lines)
    commands.append("ET Q")
    doc.update_stream(int(active.split()[0]), "\n".join(commands).encode("ascii"))
    doc.xref_set_key(ref, "F", "0")  # Print only the static margin labels.
    doc.xref_set_key(ref, "H", "/P")
    doc.xref_set_key(ref, "AP/R", active)
    doc.xref_set_key(ref, "AP/D", normal)
    # Edge's Acrobat renderer also needs the icon entries on the button.
    doc.xref_set_key(ref, "MK", f"<< /TP 1 /I {normal} /RI {active} >>")
