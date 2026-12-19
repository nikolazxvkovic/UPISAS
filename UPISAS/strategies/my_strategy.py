"""EarlyWarning: proactive, QoS-aware scaling for RAMSES (FoAS assignment, Section IV), as a UPISAS strategy.

Every 5 s, for every service, the first rule that holds is applied (Fig. 4 / Algorithm 1 of the report):

  1) Replace failed instances (RAMSES).  A FAILED/SHUTDOWN instance, one that stays UNREACHABLE, one that boots for
     too long, or one that vanished from the architecture is removed, and the service is brought back to its target
     number of instances right away.
  2) Reactive rule (RAMSES).  An instance that violates the availability or response-time requirement in
     PERSISTENCE consecutive windows is *replaced*: a fresh instance is started and, once it serves requests, the bad
     one is removed if it is still bad. If it is good again now that it shares the traffic, it was overloaded rather
     than faulty: it is kept and the target grows by one, so the replacement adds capacity instead of swapping it.
  3) Early scale-out (new).  If the service response time R is rising (trend r > 0) and has stayed above
         T_warn = T_max - r (tau + d_p) - m      (clipped to [0.45 T_max, T_max - m])
     for d_p seconds, k instances are added (Eq. 2), so the capacity is there before R reaches T_max.
  4) Scale-in (new).  An instance above the target is removed when the load per instance after removal stays below
     lambda_cap, R < 0.7 T_warn for 60 s, and no scaling action happened in the last 120 s.

Learned at runtime: tau (start-up time of a new instance) and lambda_cap (load one instance can handle).
A service is not judged while a service it depends on is being repaired (RAMSES dependency rule), so a slow
restaurant does not make us replace healthy ordering instances.

run_challenge.py executes one operation per cycle (strategy.knowledge.plan_data). When a cycle needs several
operations, plan() sends all but the last itself and leaves the last one in plan_data.
"""
import math
import time
from collections import deque

from UPISAS.strategy import Strategy

# --------------------------------------------------------------------------------------------- QoS requirements
# A: minimum availability, R: maximum average response time (ms). ORDERING uses the challenge's 800 ms objective.
QOS = {
    "ORDERING-SERVICE": {"A": 0.87, "R": 800},
    "RESTAURANT-SERVICE": {"A": 0.90, "R": 90},
    "PAYMENT-PROXY-SERVICE": {"A": 0.92, "R": 500},
    "DELIVERY-PROXY-SERVICE": {"A": 0.92, "R": 500},
}
DEPENDENCIES = {"ORDERING-SERVICE": ["RESTAURANT-SERVICE", "PAYMENT-PROXY-SERVICE", "DELIVERY-PROXY-SERVICE"]}

# ------------------------------------------------------------------------------------------- parameters (Table I)
CYCLE_S = 5
PERSISTENCE = 2              # consecutive violating windows before an instance counts as bad
MIN_REQUESTS = 3             # an instance window with fewer requests is not judged
UNREACHABLE_CYCLES = 2       # consecutive UNREACHABLE snapshots before an instance counts as dead
MAX_BOOT_S = 120             # a BOOTING instance older than this is dead
PENDING_TIMEOUT_S = 90       # an add that never shows up as ACTIVE is forgotten after this

R_SMOOTHING = 3              # cycles averaged into R (15 s)
TREND_WINDOW_S = 30          # window for the slopes r and lambda'
MARGIN_FRACTION = 50 / 800   # m = max(2 sigma_R, this * T_max); 50 ms for T_max = 800 ms
PERSISTENCE_DP_S = 10        # d_p
TWARN_MIN_FRACTION = 0.45     # T_warn >= 0.45 T_max
TAU_INIT, TAU_MIN, TAU_MAX = 20.0, 10.0, 60.0
EMA_NEW = 0.3                # x <- 0.3 x_new + 0.7 x, for tau and lambda_cap
K_MAX = 3                    # instances added per early scale-out
N_MAX = 4                    # instances per service (resource budget)
MAX_INSTANCES = 6            # instances of one service at a time, starting and retiring ones included

SCALE_IN_FRACTION = 0.7      # R < 0.7 T_warn ...
SCALE_IN_QUIET_S = 60        # ... for 60 s
SCALE_IN_COOLDOWN_S = 120    # no scaling action in the last 120 s


# --------------------------------------------------------------------------------------------------- helpers
def split_instance_id(instance_id):
    """'ordering-service@sefa-ordering-service:58086' -> ('ordering-service', 'sefa-ordering-service', 58086)"""
    implementation, rest = instance_id.split("@")
    address, port = rest.rsplit(":", 1)
    return implementation, address, int(port)


def counters(snapshot):
    """Cumulative (requests, failures, duration of successful requests) of one instance snapshot.
    As in RAMSES, status >= 500 is a failure."""
    requests = failures = duration = 0
    for metric in (snapshot.get("httpMetrics") or {}).values():
        for outcome in ((metric or {}).get("outcomeMetrics") or {}).values():
            count = outcome.get("count") or 0
            requests += count
            if (outcome.get("status") or 0) >= 500:
                failures += count
            else:
                duration += outcome.get("totalDuration") or 0
    return requests, failures, duration


def slope(points):
    """Least-squares slope of [(t, y), ...]; 0 with fewer than 3 points."""
    if len(points) < 3:
        return 0.0
    n = len(points)
    mt = sum(t for t, _ in points) / n
    my = sum(y for _, y in points) / n
    var = sum((t - mt) ** 2 for t, _ in points)
    return sum((t - mt) * (y - my) for t, y in points) / var if var > 0 else 0.0


def is_dead_status(snapshot):
    status = snapshot.get("status")
    return status in ("FAILED", "SHUTDOWN") or bool(snapshot.get("failed")) or bool(snapshot.get("shutdown"))


def is_unreachable(snapshot):
    return snapshot.get("status") == "UNREACHABLE" or bool(snapshot.get("unreachable"))


# ----------------------------------------------------------------------------------- estimators (Fig. 5 classes)
class ResponseTimeEstimator:
    """R (request-weighted response time, smoothed over R_SMOOTHING cycles), its trend r, and the load lambda."""

    def __init__(self):
        self.raw = deque(maxlen=R_SMOOTHING)   # (ok requests, duration) per cycle
        self.r_history = deque()               # (t, R)
        self.load_history = deque()            # (t, lambda)
        self.R = None
        self.availability = None
        self.load = 0.0

    def update(self, now, requests, failures, duration, dt):
        ok = requests - failures
        self.availability = ok / requests if requests > 0 else None
        self.load = requests / dt if dt > 0 else 0.0
        self.raw.append((ok, duration))
        total_ok = sum(o for o, _ in self.raw)
        if total_ok > 0:
            self.R = sum(d for _, d in self.raw) / total_ok
            self.r_history.append((now, self.R))
        self.load_history.append((now, self.load))
        for history in (self.r_history, self.load_history):
            while history and now - history[0][0] > TREND_WINDOW_S:
                history.popleft()

    def reset(self):
        """Forget R and its trend after the instance set changed: the old values describe the old
        configuration (RAMSES likewise drops a service's QoS history after adapting it)."""
        self.raw.clear()
        self.r_history.clear()
        self.R = None

    @property
    def trend(self):
        """r in ms/s; 0 when R is falling."""
        return max(0.0, slope(list(self.r_history)))

    @property
    def load_trend(self):
        return slope(list(self.load_history))

    @property
    def noise(self):
        values = [v for _, v in self.r_history]
        if len(values) < 3:
            return 0.0
        mean = sum(values) / len(values)
        return math.sqrt(sum((v - mean) ** 2 for v in values) / (len(values) - 1))


class ProvisioningDelayEstimator:
    """tau: time from an addInstances request until the new instance is ACTIVE, plus one cycle to see its effect."""

    def __init__(self):
        self.tau = TAU_INIT

    def observe(self, seconds):
        measured = seconds + CYCLE_S
        self.tau = min(TAU_MAX, max(TAU_MIN, EMA_NEW * measured + (1 - EMA_NEW) * self.tau))


class CapacityModel:
    """lambda_cap: load per instance at which R enters the warning zone; and the load forecast."""

    def __init__(self):
        self.capacity = None

    def observe_warning_zone(self, load_per_instance):
        if load_per_instance <= 0:
            return
        self.capacity = (load_per_instance if self.capacity is None
                         else EMA_NEW * load_per_instance + (1 - EMA_NEW) * self.capacity)

    def too_optimistic(self):
        if self.capacity is not None:
            self.capacity *= 0.8

    def instances_needed(self, load, load_trend, tau, n):
        """Eq. (2): k = min(k_max, n_max - n, max(1, ceil(lambda_pred / lambda_cap) - n))."""
        if self.capacity is None or self.capacity <= 0:
            needed = 1
        else:
            predicted = max(load, load + load_trend * tau)
            needed = max(1, math.ceil(predicted / self.capacity) - n)
        return max(0, min(K_MAX, N_MAX - n, needed))


# ------------------------------------------------------------------------------------------- per-service state
class ServiceState:
    def __init__(self, service_id):
        self.service_id = service_id
        self.implementation = None
        self.target = None              # instances the service should have
        self.minimum = None             # never scale in below the initial number of instances
        self.known = set()              # instance ids seen in the architecture
        self.pending = []               # [t_request, number, ids_before, kind]
        self.retiring = {}              # instance id -> time it was marked bad (removed once replaced)
        self.last_scaling = -1e9
        self.warn_since = None          # t_cross
        self.quiet_since = None         # since when R < 0.7 T_warn
        self.t_warn = None
        self.check_capacity = None      # (time, R at scale-out) to see whether R dropped as expected
        self.rt = ResponseTimeEstimator()
        self.capacity = CapacityModel()
        self.instances = {}             # this cycle: instance id -> classification
        self.unhealthy = False          # this cycle: being repaired (dependants wait)


class MyStrategy(Strategy):
    """EarlyWarning on top of the re-created RAMSES failure handling and reactive rule."""

    def __init__(self, exemplar):
        super().__init__(exemplar)
        self.state = {s: ServiceState(s) for s in QOS}
        self.tau = ProvisioningDelayEstimator()
        self.prev_counters = {}         # instance id -> cumulative counters at the previous cycle
        self.violations = {}            # instance id -> consecutive violating windows
        self.unreachable = {}           # instance id -> consecutive UNREACHABLE snapshots
        self.boot_started = {}          # instance id -> first time seen BOOTING
        self.instance_rt = {}           # instance id -> last window response time
        self.served = set()             # instances that had a window with requests and good QoS
        self.removed = set()            # dead instances we already removed: ignored while they are still listed
        self.last_time = None
        self.start = time.monotonic()
        self.services = {}

    # ================================================================================================ Analyse
    def analyze(self):
        now = time.monotonic()
        dt = CYCLE_S if self.last_time is None else max(1e-3, now - self.last_time)
        self.last_time = now
        self.services = self.knowledge.monitored_data["services"][-1]

        for service_id, st in self.state.items():
            st.instances, st.unhealthy = {}, False
            service = self.services.get(service_id)
            if service is None:
                if st.known:
                    print(f"[Analyse]\t{service_id}: left the architecture, all instances lost")
                    st.known = set()
                st.unhealthy = st.target is not None  # being repaired until it is back
                st.pending = [p for p in st.pending if now - p[0] <= PENDING_TIMEOUT_S]
                continue
            st.implementation = service["currentImplementationId"]
            listed = set(service.get("instances") or []) - self.removed
            lost = st.known - listed - set(st.retiring)
            if lost:
                print(f"[Analyse]\t{service_id}: instance(s) disappeared: {sorted(lost)}")
                st.unhealthy = True
            for instance_id in lost:
                st.retiring.pop(instance_id, None)
            st.known = listed
            for instance_id in list(st.retiring):
                if instance_id not in listed:
                    del st.retiring[instance_id]
            if service.get("snapshot") is None:
                # The probe call failed (it times out under load): no data is not the same as all dead
                print(f"[Analyse]\t{service_id}: no snapshot this cycle")
                st.unhealthy = st.unhealthy or bool(st.pending or st.retiring)
                continue
            self._analyse_service(service_id, st, service, now, dt)

        return True

    def _analyse_service(self, service_id, st, service, now, dt):
        qos = QOS[service_id]
        requests = failures = duration = 0
        snapshots = {s.get("instanceId"): s for s in service["snapshot"] if s.get("instanceId")}
        # If no instance is ACTIVE, the service is down: an UNREACHABLE instance counts as dead right away
        # instead of after UNREACHABLE_CYCLES (every cycle of waiting is a cycle without ordering)
        service_down = not any(s.get("status") == "ACTIVE" and not is_unreachable(s) for s in snapshots.values())

        for instance_id in st.known:
            snap = snapshots.get(instance_id)
            if snap is None:
                st.instances[instance_id] = "unknown"
                continue
            # Window counters of this instance (counters restart when an instance restarts)
            current = counters(snap)
            previous = self.prev_counters.get(instance_id)
            self.prev_counters[instance_id] = current
            window = None
            if previous is not None:
                if current[0] < previous[0]:
                    previous = (0, 0, 0)
                window = tuple(c - p for c, p in zip(current, previous))
                requests, failures, duration = requests + window[0], failures + window[1], duration + window[2]

            status = snap.get("status")
            self.unreachable[instance_id] = self.unreachable.get(instance_id, 0) + 1 if is_unreachable(snap) else 0
            # An instance we are still waiting for can be UNREACHABLE while it starts: that does not make it dead
            starting = any(instance_id not in before for _, _, before, _ in st.pending)
            if is_dead_status(snap) or (not starting and (self.unreachable[instance_id] >= UNREACHABLE_CYCLES
                    or (service_down and self.unreachable[instance_id] > 0))):
                st.instances[instance_id] = "dead"
                continue
            if status == "BOOTING" or snap.get("booting"):
                started = self.boot_started.setdefault(instance_id, now)
                st.instances[instance_id] = "dead" if now - started > MAX_BOOT_S else "booting"
                continue
            if status != "ACTIVE":
                st.instances[instance_id] = "unknown"
                continue

            # Per-instance QoS of this window
            bad_window = False
            if window is not None and window[0] >= MIN_REQUESTS:
                ok = window[0] - window[1]
                availability = ok / window[0]
                rt = window[2] / ok if ok > 0 else None
                if rt is not None:
                    self.instance_rt[instance_id] = rt
                bad_window = availability < qos["A"] or (rt is not None and rt > qos["R"])
                self.violations[instance_id] = self.violations.get(instance_id, 0) + 1 if bad_window else 0
                if not bad_window:
                    self.served.add(instance_id)
            bad = self.violations.get(instance_id, 0) >= PERSISTENCE
            st.instances[instance_id] = "retiring" if instance_id in st.retiring else ("bad" if bad else "healthy")

        # Service-level measurements: R, A, lambda, r, T_warn
        st.rt.update(time.monotonic(), requests, failures, duration, dt)
        healthy = self._count(st, "healthy")
        if st.target is None and (healthy or self._count(st, "booting")):
            st.target = st.minimum = max(1, healthy + self._count(st, "booting"))
        st.t_warn = self._warning_threshold(st, qos["R"])

        R = st.rt.R
        if R is not None:
            if st.t_warn <= R < qos["R"] and healthy:
                st.capacity.observe_warning_zone(st.rt.load / healthy)
            st.warn_since = (st.warn_since or now) if R >= st.t_warn else None
            st.quiet_since = (st.quiet_since or now) if R < SCALE_IN_FRACTION * st.t_warn else None
            if st.check_capacity and now - st.check_capacity[0] >= 2 * CYCLE_S:
                if R >= 0.9 * st.check_capacity[1]:
                    st.capacity.too_optimistic()  # the new instances helped less than lambda_cap predicted
                st.check_capacity = None

        # Resolve pending adds: a new instance that is ACTIVE ends the pending state and gives a tau sample
        active_now = {i for i, c in st.instances.items() if c in ("healthy", "bad", "retiring")}
        for entry in list(st.pending):
            t_request, number, before, kind = entry
            new_active = active_now - before
            if len(new_active) >= number:
                if kind == "scale-out":
                    self.tau.observe(now - t_request)
                st.pending.remove(entry)
                for other in st.pending:  # these instances are taken: they do not count for the other adds
                    other[2].update(sorted(new_active)[:number])
                print(f"[Analyse]\t{service_id}: new instance(s) ACTIVE after {now - t_request:.0f} s "
                      f"(tau = {self.tau.tau:.0f} s)")
            elif now - t_request > PENDING_TIMEOUT_S:
                st.pending.remove(entry)

        st.unhealthy = st.unhealthy or bool(st.pending or st.retiring) or any(
            c in ("dead", "bad") for c in st.instances.values())
        print(f"[Analyse]\t{service_id}: "
              f"A={'-' if st.rt.availability is None else f'{st.rt.availability:.2f}'} "
              f"R={'-' if R is None else f'{R:.0f}'} ms r={st.rt.trend:.1f} ms/s T_warn={st.t_warn:.0f} "
              f"load={st.rt.load:.1f}/s instances={dict(sorted(st.instances.items()))}")

    def _warning_threshold(self, st, t_max):
        """Eq. (1): T_warn = T_max - r (tau + d_p) - m, clipped to [0.45 T_max, T_max - m]."""
        margin = max(2 * st.rt.noise, MARGIN_FRACTION * t_max)
        margin = min(margin, (1 - TWARN_MIN_FRACTION) * t_max)
        t_warn = t_max - st.rt.trend * (self.tau.tau + PERSISTENCE_DP_S) - margin
        return min(t_max - margin, max(TWARN_MIN_FRACTION * t_max, t_warn))

    @staticmethod
    def _count(st, classification):
        return sum(c == classification for c in st.instances.values())

    # =================================================================================================== Plan
    def plan(self):
        now = time.monotonic()
        operations = []
        for service_id, st in self.state.items():
            if st.implementation is None:
                continue
            ops = (self._forced(service_id, st, now)
                   or self._reactive(service_id, st, now)
                   or self._early_scale_out(service_id, st, now)
                   or self._scale_in(service_id, st, now)
                   or self._weights_for_new_instances(service_id, st))
            operations.extend(ops or [])

        if not operations:
            return False
        # run_challenge.py executes plan_data (one operation); send the others here
        for op in operations[:-1]:
            try:
                self.execute(op, with_validation=False)
            except Exception as e:
                print(f"[Execute]\tfailed: {e}")
        self.knowledge.plan_data = operations[-1]
        return True

    # Rule 1 -------------------------------------------------------------------------------------------------
    def _forced(self, service_id, st, now):
        ops = []
        for instance_id, classification in st.instances.items():
            if classification == "dead":
                print(f"[Plan]\t\t{service_id}: remove dead instance {instance_id}")
                ops.append(self._remove(instance_id))
                self.removed.add(instance_id)
                st.known.discard(instance_id)
        if st.target is None:
            return ops
        missing = min(st.target - self._alive(st), self._room(st))
        if missing > 0:
            print(f"[Plan]\t\t{service_id}: {missing} instance(s) missing, adding (forced)")
            ops.append(self._add(st, missing, now, "forced"))
        return ops

    def _alive(self, st):
        """Instances that are serving or about to: healthy, bad-but-not-yet-replaced, booting, and pending adds
        that have not shown up yet. Retiring instances are already replaced."""
        present = sum(c in ("healthy", "bad", "booting", "unknown") for c in st.instances.values())
        if not st.instances and st.known:
            present = len(st.known - set(st.retiring))  # no snapshot this cycle: trust the architecture
        seen = set(st.instances) | st.known
        requested = sum(number for _, number, _, _ in st.pending)
        unseen = max(0, requested - len(seen - st.pending[0][2])) if st.pending else 0
        return present + unseen

    def _room(self, st):
        """How many instances can still be added before the service has MAX_INSTANCES at a time."""
        return max(0, MAX_INSTANCES - self._alive(st) - len(st.retiring))

    # Rule 2 -------------------------------------------------------------------------------------------------
    def _reactive(self, service_id, st, now):
        ops = []
        # Once the replacements serve requests, look at the retiring instances again
        healthy = [i for i, c in st.instances.items() if c == "healthy" and i in self.served]
        for instance_id in list(st.retiring):
            if len(healthy) + len(st.retiring) > (st.target or 1):
                if self.violations.get(instance_id, 0) == 0:
                    # Good again now that it shares the traffic: it was overloaded, not faulty. Removing it would
                    # leave as many instances as before, so keep it and count it as extra capacity instead.
                    print(f"[Plan]\t\t{service_id}: {instance_id} recovered with the replacement, keeping it")
                    del st.retiring[instance_id]
                    st.target = (st.target or 1) + 1
                    st.last_scaling = now
                    continue
                print(f"[Plan]\t\t{service_id}: replacement serves requests, still bad, removing {instance_id}")
                ops.append(self._remove(instance_id))
                del st.retiring[instance_id]
                st.known.discard(instance_id)
                self.violations.pop(instance_id, None)
                st.rt.reset()
                st.warn_since = st.quiet_since = None
        if ops:
            return ops
        if self._dependency_unhealthy(service_id):
            return []  # RAMSES: wait until the services this one depends on are repaired
        bad = [i for i, c in st.instances.items() if c == "bad"]
        if not bad:
            return []
        bad = bad[:self._room(st)]
        if not bad:
            return []
        for instance_id in bad:
            st.retiring[instance_id] = now
        print(f"[Plan]\t\t{service_id}: replacing bad instance(s) {bad}")
        ops.append(self._add(st, len(bad), now, "replace"))
        return ops

    def _dependency_unhealthy(self, service_id):
        return any(self.state[d].unhealthy for d in DEPENDENCIES.get(service_id, []))

    # Rule 3 -------------------------------------------------------------------------------------------------
    def _early_scale_out(self, service_id, st, now):
        R = st.rt.R
        n = self._alive(st)
        if (R is None or st.pending or st.retiring or st.warn_since is None or st.rt.trend <= 0
                or now - st.warn_since < PERSISTENCE_DP_S or n >= N_MAX
                or self._dependency_unhealthy(service_id)):
            return []
        k = st.capacity.instances_needed(st.rt.load, st.rt.load_trend, self.tau.tau, n)
        k = min(k, self._room(st))
        if k <= 0:
            return []
        print(f"[Plan]\t\t{service_id}: early scale-out, R={R:.0f} ms >= T_warn={st.t_warn:.0f} ms for "
              f"{now - st.warn_since:.0f} s, r={st.rt.trend:.1f} ms/s, adding {k}")
        st.target = (st.target or n) + k
        st.warn_since = None
        st.check_capacity = (now, R)
        return [self._add(st, k, now, "scale-out")]

    # Rule 4 -------------------------------------------------------------------------------------------------
    def _scale_in(self, service_id, st, now):
        healthy = [i for i, c in st.instances.items() if c == "healthy"]
        n = len(healthy)
        if (st.target is None or n <= (st.minimum or 1) or n < st.target or st.pending or st.retiring
                or st.quiet_since is None or now - st.quiet_since < SCALE_IN_QUIET_S
                or now - st.last_scaling < SCALE_IN_COOLDOWN_S or self._dependency_unhealthy(service_id)):
            return []
        capacity = st.capacity.capacity
        if capacity is not None and st.rt.load / (n - 1) >= capacity:
            return []
        worst = max(healthy, key=lambda i: self.instance_rt.get(i, 0.0))
        print(f"[Plan]\t\t{service_id}: scale in, removing {worst}")
        st.target -= 1
        st.last_scaling = now
        st.known.discard(worst)
        st.rt.reset()
        st.quiet_since = None
        return [self._remove(worst)]

    # Load balancing -----------------------------------------------------------------------------------------
    def _weights_for_new_instances(self, service_id, st):
        """Once any weight is set, an instance without a weight gets no traffic: give new instances 1/n."""
        weights = ((self.services.get(service_id) or {}).get("instanceConfig") or {}).get("loadBalancerWeights")
        if not weights:
            return []
        active = [i for i, c in st.instances.items() if c in ("healthy", "bad", "retiring")]
        unweighted = [i for i in active if i not in weights]
        if not unweighted:
            return []
        n_old = len(active) - len(unweighted)
        new_weights = {i: weights[i] * n_old / len(active) for i in active if i in weights}
        new_weights.update({i: 1 / len(active) for i in unweighted})
        return [{"operation": "changeLBWeights",
                 "parameters": {"serviceId": service_id, "newWeights": new_weights,
                                "instancesToRemoveWeightOf": [i for i in weights if i not in active]}}]

    # Operations ---------------------------------------------------------------------------------------------
    def _add(self, st, number, now, kind):
        st.pending.append([now, number, st.known | set(st.instances), kind])
        if kind != "forced":
            st.last_scaling = now
        return {"operation": "addInstances",
                "parameters": {"serviceImplementationName": st.implementation, "numberOfInstances": number}}

    @staticmethod
    def _remove(instance_id):
        implementation, address, port = split_instance_id(instance_id)
        return {"operation": "removeInstance",
                "parameters": {"serviceImplementationName": implementation, "address": address, "port": port}}
