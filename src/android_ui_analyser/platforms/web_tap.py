"""Bind a semantic tap to the browser control from the resolution snapshot."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..errors import UsageError
from ..schema import Element
from .web_tree import _bounds, _type_name


def refused() -> UsageError:
    return UsageError(
        "the browser control is covered, disabled, or no longer matches the observation",
        code="unsafe_action_target",
        hint="Inspect the current screen or dismiss the obstruction before tapping the control.",
    )


@dataclass
class TapBinding:
    # The merged bounds are in screenshot pixels, the original node in frame CSS pixels.
    node: dict[str, Any]
    bounds: list[float]
    frame: Any = None
    clip: dict[str, float] | None = None

    def request(self, element: Element, x: int, y: int) -> dict[str, Any]:
        left, top, right, bottom = element.bounds
        return {
            "facts": {key: self.node.get(key) for key in
                      ("tag", "role", "input_type", "resource_id", "text", "description",
                       "navigation_blocked")},
            "bounds": self.node["bounds"], "clip": self.clip,
            "aim": [(x - left) / (right - left), (y - top) / (bottom - top)],
        }


def binding_for(
    bindings: list[TapBinding], element: Element, viewport: tuple[int, int]
) -> TapBinding:
    matches = [
        binding for binding in bindings
        if _bounds({"bounds": binding.bounds}, viewport) == element.bounds
        and _type_name(binding.node) == element.type
        and binding.node.get("resource_id") == element.resource_id
        and binding.node.get("text") == element.text
        and (element.named_by or binding.node.get("description") == element.content_desc)
    ]
    if len(matches) != 1:
        raise refused()
    return matches[0]


# A custom component may repeat its button role on an inner surface. Two
# indistinguishable controls at one point cannot be bound safely. Keep the
# inner surface, where the click actually lands, and preserve disabled state.
# This runs before both publication and live revalidation.
BUTTON_SURFACES = r"""
(candidates, parentOf) => {
  const isButton = c => c.role === 'button' || (c.tag === 'button' && !c.role);
  const byElement = new Map(candidates.map(c => [c.element, c]));
  const wrappers = new Set();
  for (const child of candidates) {
    if (!isButton(child) || !(child.text || child.description)) continue;
    let node = parentOf(child.element);
    while (node && !byElement.get(node)?.clickable) node = parentOf(node);
    const parent = byElement.get(node);
    if (!parent || !isButton(parent) || child.resource_id !== parent.resource_id ||
        child.text !== parent.text || child.description !== parent.description ||
        !child.bounds.every((v, i) => Math.abs(v - parent.bounds[i]) < 0.51)) continue;
    // Two different controls may have the same *visible slice* at a scroll edge.
    const inner = child.element.getBoundingClientRect();
    const outer = parent.element.getBoundingClientRect();
    if (['left', 'top', 'right', 'bottom'].some(k => Math.abs(inner[k] - outer[k]) >= 0.51)) continue;
    child.enabled = child.enabled && parent.enabled;
    child.focused = child.focused || parent.focused;
    if (parent.busy) child.busy = true;
    if (parent.navigation_blocked) child.navigation_blocked = true;
    wrappers.add(parent);
  }
  return wrappers.size ? candidates.filter(c => !wrappers.has(c)) : candidates;
}
"""


# A click may land on the target or its decorative descendants. A nested control
# owns its own pointer events. Build the interactive set once for the document.
POINTER_HIT_TEST = r"""
candidates => {
  const parent = node => node.assignedSlot || node.parentElement || node.getRootNode()?.host;
  const interactive = new Set(candidates.filter(c => c.clickable).map(c => c.element));
  return ({element, bounds}, aim = [0.5, 0.5]) => {
    const owns = hit => {
      for (let node = hit; node; node = parent(node)) {
        if (node === element) return true;
        if (interactive.has(node)) return false;
      }
      return false;
    };
    const [l, t, r, b] = bounds;
    const middleX = (l + r) / 2, middleY = (t + b) / 2;
    const insetX = Math.min(1, (r - l) / 2), insetY = Math.min(1, (b - t) / 2);
    const points = [[l + aim[0] * (r - l), t + aim[1] * (b - t)]];
    for (const y of [middleY, t + insetY, b - insetY]) {
      for (const x of [middleX, l + insetX, r - insetX]) points.push([x, y]);
    }
    for (const [px, py] of points) {
      const x = Math.floor(px), y = Math.floor(py);
      let hit = document.elementFromPoint(x, y);
      while (hit?.shadowRoot?.elementFromPoint) {
        const inner = hit.shadowRoot.elementFromPoint(x, y);
        if (!inner || inner === hit || inner.getRootNode() === document) break;
        hit = inner;
      }
      if (!owns(hit)) continue;
      const rect = element.getBoundingClientRect();
      return {element, x, y, owns,
              position: {x: x - rect.left - (element.clientLeft || 0),
                         y: y - rect.top - (element.clientTop || 0)},
              fraction: [(x - l) / (r - l), (y - t) / (b - t)]};
    }
    return null;
  };
}
"""

# Match the particular control from the resolution snapshot before sending input.
PICK_TARGET = r"""
(candidates, request) => {
  const targets = candidates.filter(c =>
    Object.entries(request.facts).every(([key, value]) => (c[key] ?? null) === value) &&
    c.bounds.every((v, i) => Math.abs(v - request.bounds[i]) < 0.51)
  );
  if (targets.length !== 1 || !targets[0].enabled) return null;
  const pick = (""" + POINTER_HIT_TEST + r""")(candidates);
  return pick(targets[0], request.aim);
}
"""
