import math

_MOTION = {
    'fringe':    (0.42, 0.120, 0.20, 0.025, 0.24, 0.75, 0.80),
    'hair':      (0.23, 0.065, 0.47, 0.240, 1.02, 0.90, 1.00),
    'cloth':     (0.25, 0.085, 0.34, 0.300, 0.95, 0.95, 0.95),
    'sleeve':    (0.30, 0.095, 0.27, 0.170, 0.68, 0.92, 0.95),
    'tail':      (0.26, 0.078, 0.41, 0.200, 1.05, 0.84, 0.85),
    'ribbon':    (0.26, 0.092, 0.32, 0.260, 0.90, 0.73, 1.10),
    'body_soft': (0.77, 0.155, 0.33, 0.055, 0.34, 1.85, 0.55),
    'other':     (0.34, 0.101, 0.27, 0.135, 0.62, 0.95, 0.85),
}

def calculate_chain(region, positions, reference=52.0):
    if not positions or not all(math.isfinite(x) for point in positions for x in point):
        raise ValueError('物理链的静止坐标无效')
    damping, spring, translation, wind, angle, mass, sensitivity = _MOTION[region]
    segments = [math.dist(a, b) for a, b in zip(positions, positions[1:])]
    length = sum(segments)
    count = len(segments)

    chord = math.dist(positions[0], positions[-1])
    reach = length / max(1e-6, reference)
    curve = (length - chord) / length if length else 0.0
    load = min(1.0, sensitivity * (0.50 * count / (count + 4)
                                   + 0.40 * reach / (reach + 0.65) + 0.30 * curve))
    damping += (1.0 - damping) * 0.36 * load
    spring += 0.080 * load
    translation /= 1.0 + 1.4 * load
    wind /= 1.0 + 2.0 * load
    angle /= 1.0 + 0.9 * load
    values = []
    distance = 0.0
    for i in range(len(positions)):
        progress = distance / length if length > 1e-6 else i / max(1, count)
        node_angle = angle * (0.64 + 0.65 * progress ** 0.8)
        node_mass = mass * (1.10 - 0.22 * progress) / (1.0 + 0.22 * load)
        elasticity = 1.0 - 0.12 * load * (1.0 - progress)
        values.append((node_angle, node_mass, elasticity))
        if i < count:
            distance += segments[i]

    group = ('计算·%s/%d段' % (region, count), 0.0, damping, spring, wind, translation,
             100.0, 0.10, angle, mass, 1.0)
    return group, values
