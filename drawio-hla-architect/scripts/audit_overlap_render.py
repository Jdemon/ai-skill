#!/usr/bin/env python3
"""Render-accurate overlap auditor for draw.io HLA/HLD diagrams.

Static XML checks (qa_verify_hla.py) cannot see the FINAL orthogonal router output:
jetty offsets, arc jumps, label anchoring and export cropping all shift geometry.
This tool exports every page to SVG via the draw.io Desktop CLI, then audits the
RENDERED geometry for five collision classes:

  1. EDGE-LABEL over NODE        — an edge's label box sits on another component
  2. LABEL-LABEL                 — two edge labels overlap each other
  3. EDGE-LABEL over NODE-LABEL  — an edge label covers a component's name text
  4. EDGE-PATH through NODE      — a connector wire cuts through an unrelated box
  5. WIRE through LABEL          — a connector wire strikes through another edge's label text

Semantics handled (learned from real banking HLA/HLD audits):
  * model geometry is authoritative for path-rendered pods (k8s icons render as <path>)
  * export crop offset is derived by MAJORITY VOTE of rendered rects vs model rects
  * parent-chain geometry accumulation for nested groups (HLD tabs)
  * per-cell rendered rects override model rects inside scaled/moved groups
  * edgeLabel vertices parented to an edge are that edge's own label, not nodes;
    a label's own wire (and its parent edge's wire) never counts as a strike
  * swimlanes, group containers, sequence lifelines (tall boxes), strokeless
    backgrounds, dashed arrowless separators and legend sample arrows are excluded
  * node text centered INSIDE its own box is clamped to the box (no phantom overflow)
 * label boxes from the draw.io <switch> <image> fallback (EXACT text bounds);
   the CHAR_W character-count estimate is fallback only -- it hides real
   label/label and label/name collisions on bold text
 * an edge label IS checked against its own endpoint's name text (only a label
   centered inside its own node body is exempt), catching caption-over-box
 * WIRE through LABEL respects paint order: a strike is suppressed only when
   the label (opaque labelBackgroundColor plate) is drawn AFTER the wire in
   document order and therefore covers it; a wire drawn after the label
   strikes visibly, and transparent labels always count

Requirements: draw.io Desktop CLI (`drawio` on PATH, or --drawio-bin /path/to/drawio).
Pure stdlib otherwise. Exit code 0 = clean, 1 = collisions found, 2 = export failure.

Usage:
    python3 audit_overlap_render.py <diagram.drawio> [--drawio-bin drawio]
                                    [--pages 1,3,5] [--svg-dir /tmp/out] [--keep-svg]
"""
import argparse
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

NS = {'svg': 'http://www.w3.org/2000/svg', 'xhtml': 'http://www.w3.org/1999/xhtml'}
CHAR_W = 0.60          # bold 9-10px Helvetica average glyph width factor
LABEL_TOL = 6          # px tolerance for estimate-based label checks
WIRE_NODE_PAD = -2.0   # shrink node box: grazing a border is not a crossing
WIRE_LABEL_PAD = -1.0  # shrink label box: a wire on the border is not a strike
NODE_NODE_PAD = 2.0    # two components must overlap by >2px on BOTH axes to count


def parse_transform(t):
    dx = dy = 0.0
    for m in re.finditer(r'translate\(([-\d.]+)[ ,]*([-\d.]*)\)', t or ''):
        dx += float(m.group(1)); dy += float(m.group(2) or 0)
    return dx, dy


def walk(el, ox=0.0, oy=0.0, out=None):
    """Collect (cell_id, <g>, offset_x, offset_y) for every data-cell-id group."""
    if out is None:
        out = []
    t = el.get('transform')
    if t:
        dx, dy = parse_transform(t)
        ox += dx; oy += dy
    cid = el.get('data-cell-id')
    if el.tag.split('}')[-1] == 'g' and cid:
        out.append((cid, el, ox, oy))
    for ch in el:
        walk(ch, ox, oy, out)
    return out


def get_text(el):
    """Visible text with <br>/block-div boundaries preserved as newlines."""
    parts = []

    def rec(e):
        tag = e.tag.split('}')[-1] if isinstance(e.tag, str) else ''
        if tag == 'br':
            parts.append('\n')
        if e.text and e.text.strip():
            parts.append(e.text.strip())
        for ch in e:
            rec(ch)
            if ch.tail and ch.tail.strip():
                parts.append(ch.tail.strip())
            if ch.tag.split('}')[-1] in ('div', 'p'):
                parts.append('\n')
    rec(el)
    return re.sub(r' ?\n ?', '\n', ' '.join(parts)).strip()


def rect_from_switch(sw, ox, oy):
    """Exact rendered label box from a draw.io label <switch>.

    draw.io emits <foreignObject> (live HTML) followed by <image> (a raster
    fallback of the same text) inside one <switch>. The image carries the
    EXACT text bounding box, so it beats any character-count estimate: bold
    9px text differs from 0.60*fs per char by 10-25% in width, enough to hide
    a real label/label collision. Falls back to rect_from_fo.
    """
    fo = sw.find('svg:foreignObject', NS)
    if fo is None:
        return None
    if not get_text(fo):
        return None
    im = sw.find('svg:image', NS)
    if im is not None:
        try:
            w = float(im.get('width', 0)); h = float(im.get('height', 0))
            if w > 1 and h > 1:
                return (float(im.get('x', 0)) + ox, float(im.get('y', 0)) + oy, w, h)
        except ValueError:
            pass
    return rect_from_fo(fo, ox, oy)


def rect_from_fo(fo, ox, oy):
    """Estimate a rendered label box from its foreignObject div.


    draw.io emits: outer div width/height 1px, padding-top=Y margin-left=X = label
    CENTER (or LEFT edge when justify-content is unsafe flex-start); inner div
    carries font-size and text. Width = longest line * fs * CHAR_W, capped at the
    outer div width when the note wraps.
    """
    div = fo.find('xhtml:div', NS)
    if div is None:
        return None
    st = div.get('style', '')
    mpt = re.search(r'padding-top:\s*([-\d.]+)px', st)
    mml = re.search(r'margin-left:\s*([-\d.]+)px', st)
    if not (mpt and mml):
        return None
    cy = float(mpt.group(1)); cx = float(mml.group(1))
    fs = 11.0
    txt = ''
    for d in div.iter('{http://www.w3.org/1999/xhtml}div'):
        mfs = re.search(r'font-size:\s*([\d.]+)px', d.get('style', ''))
        if mfs and float(mfs.group(1)) > 0:
            fs = float(mfs.group(1))
            txt = get_text(d)
    if not txt:
        return None
    mw = re.search(r'width:\s*([\d.]+)px', st)
    maxw = float(mw.group(1)) if mw and float(mw.group(1)) > 1 else None
    lines = txt.split('\n')
    w = max(len(l) for l in lines) * fs * CHAR_W
    nlines = len(lines)
    if maxw and w > maxw:
        nlines = sum(max(1, int(len(l) * fs * CHAR_W / maxw) + 1) for l in lines)
        w = maxw
    h = nlines * fs * 1.25
    x0 = cx + ox if 'unsafe flex-start' in st else cx + ox - w / 2
    return (x0, cy + oy - h / 2, w, h)


def path_segments(d):
    """Parse absolute M/L/H/V/Z commands into line segments (arc-jump C curves skipped: <=6px)."""
    segs = []
    cur = None; start = None
    for m in re.finditer(r'([MLHVZ])\s*((?:-?[\d.]+[\s,]*)*)', d):
        c = m.group(1)
        ns = [float(x) for x in re.findall(r'-?[\d.]+', m.group(2))]
        if c == 'Z':
            if cur and start:
                segs.append((cur, start)); cur = start
            continue
        if c in ('M', 'L'):
            for k in range(0, len(ns) - 1, 2):
                p = (ns[k], ns[k + 1])
                if cur is not None:
                    segs.append((cur, p))
                if c == 'M':
                    start = p
                cur = p
        elif c == 'H':
            for x in ns:
                p = (x, cur[1]); segs.append((cur, p)); cur = p
        elif c == 'V':
            for y in ns:
                p = (cur[0], y); segs.append((cur, p)); cur = p
    return segs


def boxes_overlap(a, b, tol=0):
    ax, ay, aw, ah = a; bx, by, bw, bh = b
    return not (ax + aw <= bx + tol or bx + bw <= ax + tol or
                ay + ah <= by + tol or by + bh <= ay + tol)


def seg_rect(p1, p2, rect, pad=WIRE_NODE_PAD):
    """Liang-Barsky segment vs (padded) rectangle intersection."""
    x, y, w, h = rect
    x -= pad; y -= pad; w += 2 * pad; h += 2 * pad
    x1, y1 = p1; x2, y2 = p2
    dx, dy = x2 - x1, y2 - y1
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, x1 - x), (dx, x + w - x1), (-dy, y1 - y), (dy, y + h - y1)):
        if p == 0:
            if q < 0:
                return False
        else:
            r = q / p
            if p < 0:
                if r > t1: return False
                if r > t0: t0 = r
            else:
                if r < t0: return False
                if r < t1: t1 = r
    return True


def audit_page(svgpath, name, issues, model, model_rects, offset, rendered_rects):
    cells = walk(ET.parse(svgpath).getroot())
    # SVG paints in document order: a cell later in walk() is drawn ON TOP of
    # an earlier one. Record that order so a wire-vs-label crossing can tell
    # whether the label plate actually covers the wire or the wire strikes it.
    cell_order = {cid: idx for idx, (cid, _g, _ox, _oy) in enumerate(cells)}
    node_rects = {}

    labels = []       # (rect, text, cell_id)
    edge_paths = {}   # cell_id -> [segments]
    for cid, g, ox, oy in cells:
        if cid in ('0', '1'):
            continue

        def owned(el):
            """Iterate descendants, skipping subtrees owned by a deeper cell."""
            for sub in el:
                if sub.get('data-cell-id'):
                    continue
                yield sub
                yield from owned(sub)
        for sub in owned(g):
            tag = sub.tag.split('}')[-1]
            if tag in ('rect', 'image') and cid not in node_rects:
                r = (float(sub.get('x', 0)) + ox, float(sub.get('y', 0)) + oy,
                     float(sub.get('width', 0)), float(sub.get('height', 0)))
                if r[2] > 5 and r[3] > 5:
                    node_rects[cid] = r
            elif tag == 'path' and sub.get('fill', '') == 'none':
                segs = path_segments(sub.get('d', ''))
                segs = [((a[0] + ox, a[1] + oy), (b[0] + ox, b[1] + oy)) for a, b in segs]
                edge_paths.setdefault(cid, []).extend(segs)
            elif tag == 'switch':
                r = rect_from_switch(sub, ox, oy)
                if r:
                    labels.append((r, get_text(sub.find('svg:foreignObject', NS)), cid))
    # model rects are authoritative for path-rendered pods; shift by crop offset.
    # A svg <rect> whose SIZE differs from the model box is the label BACKGROUND band
    # (crop offset is pure translation, so a true body always size-matches). Keep the
    # model body so wire/label checks see the full pod/icon, not just its name strip.
    for nid, r in model_rects.items():
        mr = (r[0] + offset[0], r[1] + offset[1], r[2], r[3])
        cur = node_rects.get(nid)
        if cur is None or (nid not in rendered_rects and
                           (abs(cur[2] - mr[2]) > 2 or abs(cur[3] - mr[3]) > 2)):
            node_rects[nid] = mr
    # exact rendered rects win (scaled/moved groups defeat a single crop offset)
    for nid, r in rendered_rects.items():
        node_rects[nid] = r

    edges = {i for i, v in model.items() if i and not i.startswith('_') and v[0] == 'edge'}
    verts = {i for i, v in model.items() if i and not i.startswith('_') and v[0] == 'vertex'}
    parent_of = {i[8:]: v for i, v in model.items() if i.startswith('_parent_')}
    node_labels = [l for l in labels if l[2] in verts]
    edge_labels = [l for l in labels if l[2] in edges]

    # effective node box = union(rect, external labels); internal text clamped to box
    eff = {}
    for cid in verts:
        rs = []
        nr0 = node_rects.get(cid)
        if nr0:
            rs.append(nr0)
        for r, txt, c in node_labels:
            if c == cid:
                if nr0:
                    cx = r[0] + r[2] / 2; cy = r[1] + r[3] / 2
                    if nr0[0] <= cx <= nr0[0] + nr0[2] and nr0[1] <= cy <= nr0[1] + nr0[3]:
                        continue
                rs.append(r)
        if rs:
            x = min(r[0] for r in rs); y = min(r[1] for r in rs)
            x2 = max(r[0] + r[2] for r in rs); y2 = max(r[1] + r[3] for r in rs)
            eff[cid] = (x, y, x2 - x, y2 - y)

    # exclusions: lanes, containers, edgeLabel vertices, lifelines, strokeless backgrounds
    big = {i for i, v in model.items() if i and not i.startswith('_') and
           ('swimlane' in v[1] or 'edgeLabel' in v[1] or i.startswith('lane_') or i.startswith('box_'))}
    for nid, r in model_rects.items():
        st = model.get(nid, ('', ''))[1]
        if r[2] > 1500 or r[3] >= 250 or st.startswith('group') or 'fillColor=none' in st or \
           ('strokeColor=none' in st and not st.startswith('text;')):
            big.add(nid)
    # Geometric CONTAINERS: a vertex whose rect strictly encloses another
    # component/title is a lane/frame/group/background band, not a box a wire
    # can "pass through". Exclude it from wire and label checks. This is
    # containment-based on purpose — dashed styling alone proves nothing
    # (dashed solid components exist); a band that does NOT enclose components
    # is still checked, since an opaque rect painted over a wire is a defect.
    def _encloses(nid, r):
        for oid in verts:
            if oid == nid or oid not in model_rects:
                continue
            oc = model_rects[oid]
            if (oc[0] >= r[0] and oc[1] >= r[1] and
                    oc[0] + oc[2] <= r[0] + r[2] and oc[1] + oc[3] <= r[1] + r[3]):
                return True
        return False
    for nid in list(model_rects):
        v = model.get(nid, ('', ''))
        if v[0] != 'vertex':
            continue
        if 'umlFrame' in v[1] or _encloses(nid, model_rects[nid]):
            big.add(nid)
    elabel_verts = {i for i, v in model.items() if i and not i.startswith('_') and
                    v[0] == 'vertex' and 'edgeLabel' in v[1]}
    big |= elabel_verts
    node_labels = [l for l in node_labels if l[2] not in elabel_verts]
    edge_labels = edge_labels + [l for l in labels if l[2] in elabel_verts]
    textonly = {i for i, v in model.items() if i and not i.startswith('_') and
                v[0] == 'vertex' and v[1].startswith('text;')}
    for nid in textonly:
        if nid in node_rects and nid not in eff:
            eff[nid] = node_rects[nid]

    def label_endpoints(c):
        eps = set(model.get('_endpoints_' + c, set()))
        if c in elabel_verts:
            pe = parent_of.get(c)
            if pe:
                eps |= model.get('_endpoints_' + pe, set())
        return eps
    # 1. edge label vs node
    for r, txt, c in edge_labels:
        eps = label_endpoints(c)
        for nid, nr in eff.items():
            if nid in big or nid in eps:
                continue
            if boxes_overlap(r, nr, tol=LABEL_TOL):
                issues.append(f"[{name}] EDGE-LABEL over NODE: '{txt[:45]}' (edge {c}) vs node {nid}")
    # 2. edge label vs edge label
    for i in range(len(edge_labels)):
        for j in range(i + 1, len(edge_labels)):
            if boxes_overlap(edge_labels[i][0], edge_labels[j][0], tol=0):
                issues.append(f"[{name}] LABEL-LABEL: '{edge_labels[i][1][:35]}' vs '{edge_labels[j][1][:35]}'")
    # 3. edge label vs node name-label
    for r, txt, c in edge_labels:
        for nr, ntxt, nc in node_labels:
            # An edge label next to its own endpoint's box can still cover that
            # node's NAME text (the common "line label over component label"
            # defect), so own endpoints are NOT exempt here: the node's own name
            # cell is exempted below when the label center sits inside the node
            # body, and every other name cell is always checked.
            if nc in big:
                continue
            nr0 = node_rects.get(nc)
            if nr0:
                cx = nr[0] + nr[2] / 2; cy = nr[1] + nr[3] / 2
                if nr0[0] <= cx <= nr0[0] + nr0[2] and nr0[1] <= cy <= nr0[1] + nr0[3]:
                    continue
            if boxes_overlap(r, nr, tol=LABEL_TOL):
                issues.append(f"[{name}] EDGE-LABEL over NODE-LABEL: '{txt[:40]}' vs '{ntxt[:30]}' ({nc})")
    # 4. edge path vs unrelated node box
    for cid, segs in edge_paths.items():
        if cid not in edges:
            continue
        st = model[cid][1]
        if 'dashed=1' in st and 'endArrow=none' in st and 'startArrow=none' in st:
            continue  # separator, not a connector
        floating = not model.get('_src_' + cid) and not model.get('_tgt_' + cid)
        total_len = sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in segs)
        for nid, nr in node_rects.items():
            if nid in big or nid not in verts or nid in textonly:
                continue
            eps = set(model.get('_endpoints_' + cid, set()))
            for e in list(eps):  # group endpoints cover their children
                for oid, par in parent_of.items():
                    if par == e:
                        eps.add(oid)
            if nid in eps:
                continue
            sp = parent_of.get(model.get('_src_' + cid, ''), '')
            if sp and sp != '1' and parent_of.get(nid, '') == sp:
                continue  # wire exits over its own group background
            npar = parent_of.get(nid, '')
            if npar and npar in big:
                gr = node_rects.get(npar)
                if gr and any(seg_rect(a, b, gr, pad=0) for a, b in segs):
                    continue  # cards of a crossed container cover the wire
            if floating and total_len < 60 and \
               all(nr[0] - 5 <= a[0] <= nr[0] + nr[2] + 5 and nr[1] - 5 <= a[1] <= nr[1] + nr[3] + 5
                   for a, b in segs):
                continue  # legend sample arrow inside its legend box
            for a, b in segs:
                if seg_rect(a, b, nr):
                    issues.append(f"[{name}] EDGE-PATH through NODE: edge {cid} vs {nid} seg {a}->{b}")
                    break
    # 5. edge path through ANOTHER edge's label
    for cid, segs in edge_paths.items():
        if cid not in edges:
            continue
        for r, txt, lc in edge_labels:
            if lc == cid:
                continue
            if lc in elabel_verts and parent_of.get(lc) == cid:
                continue  # own parent wire
            # An opaque background paints a plate over the wire ONLY if the
            # label is drawn AFTER the wire (higher document order). draw.io
            # usually emits edge labels last, but not always: a wire can paint
            # after a plate and then strikes visibly on top of it. So an opaque
            # label suppresses the strike only when it paints above the wire.
            bg = model.get('_bg_' + lc)
            if bg is None and lc in elabel_verts:
                bg = model.get('_bg_' + parent_of.get(lc, ''))
            label_cell = lc if lc in cell_order else parent_of.get(lc, lc)
            if bg and bg not in ('none', 'transparent', 'default') and \
               cell_order.get(label_cell, -1) > cell_order.get(cid, -1):
                continue  # plate painted above this wire -> wire is hidden
            for a, b in segs:
                if seg_rect(a, b, r, pad=WIRE_LABEL_PAD):
                    issues.append(f"[{name}] WIRE through LABEL: edge {cid} strikes '{txt[:40]}' (label of {lc})")
                    break
    # 6. node vs unrelated node: two real components overlapping each other.
    # Geometry-only linting misses this for pods/icons because their rendered
    # <rect> is the name band, not the body; the render model carries the true
    # body. Containers/lanes/text-only cells are already in `big`, so only
    # genuine component-vs-component collisions remain here.
    nv = [n for n in verts if n in node_rects and n not in big]
    for i in range(len(nv)):
        a = nv[i]; ra = node_rects[a]
        for j in range(i + 1, len(nv)):
            b = nv[j]; rb = node_rects[b]
            ox = min(ra[0] + ra[2], rb[0] + rb[2]) - max(ra[0], rb[0])
            oy = min(ra[1] + ra[3], rb[1] + rb[3]) - max(ra[1], rb[1])
            if ox > NODE_NODE_PAD and oy > NODE_NODE_PAD:
                issues.append(f"[{name}] NODE-NODE: {a} overlaps {b} by {ox:.0f}x{oy:.0f}px")



def parse_model(drawio_path):
    """Per-page model: cell kinds/styles, endpoints, parents, absolute vertex rects."""
    root = ET.parse(drawio_path).getroot()
    diagrams = root.findall('diagram') if root.tag == 'mxfile' else [root]
    pages = []
    for d in diagrams:
        mg = d.find('mxGraphModel')
        if mg is None:
            pages.append((d.get('name', '?'), None, None))  # compressed page
            continue
        model = {}
        model_rects = {}
        cellmap = {c.get('id'): c for c in mg.iter('mxCell') if c.get('id')}
        for cid, c in cellmap.items():
            kind = 'edge' if c.get('edge') == '1' else ('vertex' if c.get('vertex') == '1' else 'other')
            model[cid] = (kind, c.get('style', ''))
            model['_parent_' + cid] = c.get('parent')
            if kind == 'edge':
                model['_endpoints_' + cid] = {c.get('source'), c.get('target')}
                model['_src_' + cid] = c.get('source')
                model['_tgt_' + cid] = c.get('target')
                mbg = re.search(r'labelBackgroundColor=([^;"]+)', c.get('style', ''))
                model['_bg_' + cid] = mbg.group(1) if mbg else None
            if kind == 'vertex':
                g = c.find('mxGeometry')
                if g is not None and g.get('width'):
                    model_rects[cid] = tuple(float(g.get(k, 0) or 0) for k in ('x', 'y', 'width', 'height'))

        def abs_pos(cid):
            dx = dy = 0.0; cur = cid; seen = set()
            while cur in cellmap and cur not in seen:
                seen.add(cur)
                p = cellmap[cur].get('parent')
                if p and p in cellmap and p != '1':
                    g = cellmap[p].find('mxGeometry')
                    if g is not None:
                        dx += float(g.get('x', 0) or 0); dy += float(g.get('y', 0) or 0)
                    cur = p
                else:
                    break
            return dx, dy
        for nid in list(model_rects):
            dx, dy = abs_pos(nid)
            if dx or dy:
                r = model_rects[nid]
                model_rects[nid] = (r[0] + dx, r[1] + dy, r[2], r[3])
        pages.append((d.get('name', f'page{len(pages) + 1}'), model, model_rects))
    return pages


RECT_RE = re.compile(
    r'data-cell-id="([^"]+)"><g(?: transform="translate\(([-\d.]+)[ ,]*([-\d.]*)\)")?>'
    r'<rect x="([-\d.]+)" y="([-\d.]+)" width="([\d.]+)" height="([\d.]+)"')


def crop_offset(svg_text, model_rects):
    """Majority vote of (rendered - model) offsets over size-matching rect cells."""
    votes = {}
    for m in RECT_RE.finditer(svg_text):
        cid = m.group(1)
        if cid in model_rects:
            mr = model_rects[cid]
            tx = float(m.group(2) or 0); ty = float(m.group(3) or 0)
            if abs(float(m.group(6)) - mr[2]) < 2 and abs(float(m.group(7)) - mr[3]) < 2:
                key = (round(float(m.group(4)) + tx - mr[0]), round(float(m.group(5)) + ty - mr[1]))
                votes[key] = votes.get(key, 0) + 1
    return max(votes, key=votes.get) if votes else (0.0, 0.0)


def main():
    ap = argparse.ArgumentParser(description='Render-accurate draw.io overlap audit (5 collision classes).')
    ap.add_argument('drawio_file')
    ap.add_argument('--drawio-bin', default=os.environ.get('DRAWIO_BIN', 'drawio'))
    ap.add_argument('--pages', default='', help='1-based page numbers, comma-separated (default: all uncompressed)')
    ap.add_argument('--svg-dir', default='', help='export directory (default: temp, deleted unless --keep-svg)')
    ap.add_argument('--keep-svg', action='store_true')
    args = ap.parse_args()
    if not shutil.which(args.drawio_bin) and not os.path.exists(args.drawio_bin):
        print(f"❌ draw.io CLI not found: {args.drawio_bin} (install draw.io Desktop, or --drawio-bin)"); sys.exit(2)

    pages = parse_model(args.drawio_file)
    want = {int(x) for x in args.pages.split(',') if x.strip()} if args.pages else None
    outdir = args.svg_dir or tempfile.mkdtemp(prefix='hla_overlap_')
    os.makedirs(outdir, exist_ok=True)
    issues = []
    audited = 0
    for i, (name, model, model_rects) in enumerate(pages):
        pno = i + 1
        if want and pno not in want:
            continue
        if model is None:
            print(f"⚠️  page {pno} '{name}': compressed XML, skipped (decompress in draw.io first)")
            continue
        svg = os.path.join(outdir, f'page{pno}.svg')
        r = subprocess.run([args.drawio_bin, '-x', '-f', 'svg', '--embed-svg-metadata',
                            '-o', svg, '-p', str(pno), args.drawio_file],
                           capture_output=True, text=True, timeout=120)
        if not os.path.exists(svg):
            print(f"❌ export failed page {pno} '{name}': {r.stderr.strip()[:200]}"); sys.exit(2)
        svg_text = open(svg).read()
        off = crop_offset(svg_text, model_rects)
        rendered = {}
        for m in RECT_RE.finditer(svg_text):
            tx = float(m.group(2) or 0); ty = float(m.group(3) or 0)
            rendered[m.group(1)] = (float(m.group(4)) + tx, float(m.group(5)) + ty,
                                    float(m.group(6)), float(m.group(7)))
        audit_page(svg, name, issues, model, model_rects, off, rendered)
        audited += 1

    for line in issues:
        print(line)
    print(f"AUDITED {audited} page(s) | COLLISIONS: {len(issues)}")
    if not args.keep_svg and not args.svg_dir:
        shutil.rmtree(outdir, ignore_errors=True)
    elif args.keep_svg:
        print(f"SVG exports kept in: {outdir}")
    sys.exit(1 if issues else 0)


if __name__ == '__main__':
    main()
