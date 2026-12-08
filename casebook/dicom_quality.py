"""Check the geometry recorded in the headers of one DICOM series."""

import json
import math
from collections import Counter
from itertools import groupby
from statistics import median


def dot(left, right):
    return sum(a * b for a, b in zip(left, right))


def direction_cosines(value):
    if not isinstance(value, list) or len(value) != 6 or not all(math.isfinite(v) for v in value):
        return None
    row, col = value[:3], value[3:]
    if abs(dot(row, row) - 1) > 0.01 or abs(dot(col, col) - 1) > 0.01 or abs(dot(row, col)) > 0.01:
        return None
    return row, col


def series_quality(rows):
    occurrences = len(rows)
    objects = {row['sha256']: row for row in rows}
    by_sop = Counter(row['instance_uid'] for row in objects.values())
    rows = {row['instance_uid']: row for row in objects.values()}.values()
    geometry = [(row, json.loads(row['geometry_json'])) for row in rows]
    issues = []

    def flag(code, entries):
        entries = list(entries)
        if entries:
            issues.append({'code': code, 'count': len(entries), 'entries': entries[:20]})

    flag('same_sop_different_bytes', (row['entry_id'] for row in objects.values() if by_sop[row['instance_uid']] > 1))
    sizes = Counter((row['rows'], row['columns']) for row in rows)
    flag('missing_dimensions', (row['entry_id'] for row in rows if not row['rows'] or not row['columns']))
    if len(sizes) > 1:
        flag('mixed_dimensions', (row['entry_id'] for row in rows))
    if len({g['FrameOfReferenceUID'] for _, g in geometry if g.get('FrameOfReferenceUID')}) > 1:
        flag('mixed_reference_frames', (row['entry_id'] for row in rows))
    volume = any(row['modality'] in ('CT', 'MR', 'PT', 'NM', 'RTDOSE') for row in rows)
    spacing = [(row['entry_id'], g.get('PixelSpacing')) for row, g in geometry]
    valid_spacing = [(entry, s) for entry, s in spacing if isinstance(s, list) and len(s) == 2 and min(s) > 0]
    spacing_entries = {entry for entry, _ in valid_spacing}
    if volume:
        flag('missing_or_invalid_pixel_spacing', (entry for entry, _ in spacing if entry not in spacing_entries))
    if valid_spacing:
        reference = valid_spacing[0][1]
        flag('mixed_pixel_spacing', (entry for entry, s in valid_spacing
                                     if any(abs(a - b) > max(0.001, 0.005 * b) for a, b in zip(s, reference))))
    multi = [row['entry_id'] for row in rows if (row['frames'] or 1) > 1]
    if volume:
        flag('per_frame_geometry_unverified', multi)
    orientations = [(row['entry_id'], direction_cosines(g.get('ImageOrientationPatient'))) for row, g in geometry]
    if volume:
        flag('missing_or_invalid_orientation', (entry for entry, v in orientations if v is None))
    positions = [(row['entry_id'], g.get('ImagePositionPatient')) for row, g in geometry]
    usable_positions = [(entry, pos) for entry, pos in positions
                        if isinstance(pos, list) and len(pos) == 3 and all(math.isfinite(v) for v in pos)]
    position_entries = {entry for entry, _ in usable_positions}
    if volume:
        flag('missing_position', (entry for entry, _ in positions if entry not in position_entries))
    basis = next((orient for _, orient in orientations if orient), None)
    mixed = [entry for entry, orient in orientations if basis and orient
             and (dot(basis[0], orient[0]) < 0.999 or dot(basis[1], orient[1]) < 0.999)]
    flag('mixed_orientation', mixed)
    typical = None
    if basis and not multi and not mixed and all(orient for _, orient in orientations) and len(usable_positions) == len(geometry):
        a, b = basis
        normal = [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]
        scale = math.sqrt(dot(normal, normal))
        ordered = sorted((dot(normal, pos) / scale, entry) for entry, pos in usable_positions)
        gaps = [(right - left, entry) for (left, _), (right, entry) in zip(ordered, ordered[1:])]
        flag('repeated_slice_positions', (entry for distance, entry in gaps if distance < 0.01))
        positive = [distance for distance, _ in gaps if distance >= 0.01]
        if positive:
            typical = round(median(positive), 5)
            if len(positive) >= 3:
                tolerance = max(0.05, typical * 0.15)
                flag('irregular_slice_spacing', (entry for distance, entry in gaps
                                                  if distance >= 0.01 and abs(distance - typical) > tolerance))
            declared = [(row['entry_id'], abs(g['SpacingBetweenSlices'])) for row, g in geometry
                        if g.get('SpacingBetweenSlices')]
            flag('spacing_tag_disagrees', (entry for entry, value in declared
                                           if abs(value - typical) > max(0.05, value * 0.15)))
    return {'status': 'needs_review' if issues else 'complete', 'instances': len(geometry),
            'stored_objects': len(objects), 'occurrences': occurrences,
            'geometry_scope': 'volumetric' if volume else 'header_consistency',
            'median_slice_spacing_mm': typical, 'issues': issues}


def check_batch_series(store, batch_id):
    result = {'groups': 0, 'needs_review': 0, 'flagged_series': []}
    with store.connect() as db:
        rows = db.execute("""SELECT m.entry_id,m.batch_id,m.encounter_id,d.* FROM current_manifest m
            JOIN dicom_instances d USING(sha256) WHERE (? IS NULL OR m.batch_id=?) AND m.role!='incomplete'
            ORDER BY m.batch_id,m.encounter_id,d.study_uid,d.series_uid,m.entry_id""", (batch_id, batch_id))
        for _, group in groupby(rows, key=lambda row: (row['batch_id'], row['encounter_id'],
                                                       row['study_uid'], row['series_uid'])):
            members = list(group)
            item = series_quality(members)
            result['groups'] += 1
            if item['issues']:
                result['needs_review'] += 1
                if len(result['flagged_series']) < 100:
                    result['flagged_series'].append({'entry_id': members[0]['entry_id'], **item})
    return result
