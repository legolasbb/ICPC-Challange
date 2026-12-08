#include <algorithm>
#include <bitset>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <iostream>
#include <limits>
#include <queue>
#include <vector>

namespace {

constexpr int MAXN = 505;

struct Instance {
    int n = 0;
    long long l0 = 0;
    long long budget = 0;
    std::vector<double> q;
    std::vector<long long> out_len;
    std::vector<long long> p_in;
    std::vector<long long> p_out;
    std::vector<double> s_mat;  // (n+1)*(n+1)
    std::vector<double> r_mat;  // (n+1)*(n+1)
    std::vector<std::pair<int, int>> edges;
    std::vector<std::vector<int>> adj;
    std::vector<std::vector<int>> radj;
    std::vector<int> left;
    std::vector<int> right;
    std::vector<std::bitset<MAXN>> anc;
    std::vector<std::bitset<MAXN>> desc;
    double q_sum = 0.0;
    double upper = 0.0;

    inline double gain(int u, int v) const { return s_mat[u * (n + 1) + v]; }
    inline double risk(int u, int v) const { return r_mat[u * (n + 1) + v]; }
};

struct Eval {
    bool valid = false;
    long long cost = 0;
    double gain = 0.0;
    double risk = 0.0;
    double points = 0.0;
};

Eval evaluate(const Instance& inst, const std::vector<int>& order) {
    Eval ev;
    long long ctx = inst.l0;
    long long cost = 0;
    double total_gain = 0.0;
    double total_risk = 0.0;
    for (int k = 1; k <= inst.n; ++k) {
        int a = order[k];
        if (k < inst.left[a] || k > inst.right[a]) return ev;
        cost += inst.p_in[a] * ctx + inst.p_out[a] * inst.out_len[a];
        ctx += inst.out_len[a];
        if (k < inst.n) {
            total_gain += inst.gain(a, order[k + 1]);
            total_risk += inst.risk(a, order[k + 1]);
        }
    }
    ev.cost = cost;
    ev.gain = total_gain;
    ev.risk = total_risk;
    if (cost <= inst.budget) {
        ev.valid = true;
        double quality = (inst.upper == 0.0) ? 1.0 : (inst.q_sum + total_gain) / inst.upper;
        ev.points = 100.0 * quality * std::exp(-static_cast<double>(cost) / inst.budget) *
                    std::exp(-0.002 * total_risk);
    }
    return ev;
}

bool tighten_and_compute_dag(Instance& inst) {
    const int n = inst.n;
    std::vector<int> indeg(n + 1, 0);
    for (auto [u, v] : inst.edges) {
        inst.adj[u].push_back(v);
        inst.radj[v].push_back(u);
        ++indeg[v];
    }
    std::queue<int> q;
    for (int i = 1; i <= n; ++i) {
        if (indeg[i] == 0) q.push(i);
    }
    std::vector<int> topo;
    topo.reserve(n);
    while (!q.empty()) {
        int u = q.front();
        q.pop();
        topo.push_back(u);
        for (int v : inst.adj[u]) {
            if (--indeg[v] == 0) q.push(v);
        }
    }
    if (static_cast<int>(topo.size()) != n) return false;

    inst.anc.assign(n + 1, std::bitset<MAXN>());
    inst.desc.assign(n + 1, std::bitset<MAXN>());
    for (int u : topo) {
        for (int v : inst.adj[u]) {
            inst.anc[v] |= inst.anc[u];
            inst.anc[v].set(u);
            inst.left[v] = std::max(inst.left[v], inst.left[u] + 1);
        }
    }
    for (int idx = n - 1; idx >= 0; --idx) {
        int u = topo[idx];
        for (int v : inst.adj[u]) {
            inst.desc[u] |= inst.desc[v];
            inst.desc[u].set(v);
            inst.right[u] = std::min(inst.right[u], inst.right[v] - 1);
        }
    }
    for (int i = 1; i <= n; ++i) {
        inst.left[i] = std::max(inst.left[i], 1 + static_cast<int>(inst.anc[i].count()));
        inst.right[i] = std::min(inst.right[i], n - static_cast<int>(inst.desc[i].count()));
    }
    return true;
}

bool build_greedy(const Instance& inst, double w_gain, double w_risk, double w_smith,
                  double w_urg, std::vector<int>& order) {
    const int n = inst.n;
    std::vector<int> indeg(n + 1, 0);
    for (auto [u, v] : inst.edges) ++indeg[v];
    std::vector<char> used(n + 1, 0);
    order.assign(n + 1, 0);

    std::vector<double> smith(n + 1, 0.0);
    double max_smith = 1.0;
    for (int i = 1; i <= n; ++i) {
        smith[i] = static_cast<double>(inst.out_len[i]) / static_cast<double>(inst.p_in[i]);
        max_smith = std::max(max_smith, smith[i]);
    }

    for (int k = 1; k <= n; ++k) {
        int best = -1;
        double best_score = -std::numeric_limits<double>::infinity();
        int forced = -1;
        for (int u = 1; u <= n; ++u) {
            if (used[u] || indeg[u] != 0) continue;
            if (k < inst.left[u] || k > inst.right[u]) continue;
            if (inst.right[u] == k) {
                if (forced == -1 || smith[u] < smith[forced]) forced = u;
            }
        }
        if (forced != -1) {
            best = forced;
        } else {
            for (int u = 1; u <= n; ++u) {
                if (used[u] || indeg[u] != 0) continue;
                if (k < inst.left[u] || k > inst.right[u]) continue;
                double sc = 0.0;
                if (k > 1) {
                    int prev = order[k - 1];
                    sc += w_gain * (inst.gain(prev, u) / 100.0);
                    sc -= w_risk * inst.risk(prev, u);
                }
                sc -= w_smith * (smith[u] / max_smith);
                sc -= w_urg * (static_cast<double>(inst.right[u] - k) / n);
                if (best == -1 || sc > best_score) {
                    best_score = sc;
                    best = u;
                }
            }
        }
        if (best == -1) return false;
        order[k] = best;
        used[best] = 1;
        for (int v : inst.adj[best]) --indeg[v];
    }
    return true;
}

void local_improve(const Instance& inst, std::vector<int>& order, Eval& cur,
                   std::chrono::steady_clock::time_point deadline) {
    const int n = inst.n;
    if (n <= 1) return;

    auto can_swap_adj = [&](int k) -> bool {
        int a = order[k];
        int b = order[k + 1];
        if (inst.desc[a].test(b)) return false;
        if (k + 1 > inst.right[a] || k < inst.left[b]) return false;
        return true;
    };

    // Phase 1: If over budget, greedily reduce cost with feasible adjacent swaps.
    for (int pass = 0; pass < n && !cur.valid; ++pass) {
        if (std::chrono::steady_clock::now() >= deadline) break;
        bool improved = false;
        for (int k = 1; k < n; ++k) {
            if (!can_swap_adj(k)) continue;
            int a = order[k];
            int b = order[k + 1];
            // Delta cost when swapping adjacent (a, b) -> (b, a):
            // a loses p_in[a]*out_len[b]? Wait: before: b sees out_len[a], after: a sees out_len[b].
            long long delta_cost = inst.p_in[a] * inst.out_len[b] - inst.p_in[b] * inst.out_len[a];
            if (delta_cost < 0) {
                std::swap(order[k], order[k + 1]);
                cur = evaluate(inst, order);
                improved = true;
                if (cur.valid) break;
            }
        }
        if (!improved) break;
    }
    if (!cur.valid) return;

    // Phase 2: Hill-climb points using feasible adjacent swaps.
    for (int pass = 0; pass < 32; ++pass) {
        if (std::chrono::steady_clock::now() >= deadline) break;
        bool improved = false;
        for (int k = 1; k < n; ++k) {
            if (!can_swap_adj(k)) continue;
            std::swap(order[k], order[k + 1]);
            Eval nxt = evaluate(inst, order);
            if (nxt.valid && nxt.points > cur.points + 1e-12) {
                cur = nxt;
                improved = true;
            } else {
                std::swap(order[k], order[k + 1]);
            }
        }
        if (!improved) break;
    }
}

}  // namespace

int main() {
    std::ios::sync_with_stdio(false);
    std::cin.tie(nullptr);

    auto start = std::chrono::steady_clock::now();
    auto deadline = start + std::chrono::milliseconds(1500);

    Instance inst;
    if (!(std::cin >> inst.n >> inst.l0 >> inst.budget)) return 0;
    const int n = inst.n;
    inst.q.resize(n + 1);
    inst.out_len.resize(n + 1);
    inst.p_in.resize(n + 1);
    inst.p_out.resize(n + 1);
    for (int i = 1; i <= n; ++i) {
        std::cin >> inst.q[i] >> inst.out_len[i] >> inst.p_in[i] >> inst.p_out[i];
        inst.q_sum += inst.q[i];
    }
    inst.upper = inst.q_sum + 100.0 * (n - 1);

    inst.s_mat.assign((n + 1) * (n + 1), 0.0);
    inst.r_mat.assign((n + 1) * (n + 1), 0.0);
    for (int i = 1; i <= n; ++i) {
        for (int j = 1; j <= n; ++j) {
            std::cin >> inst.s_mat[i * (n + 1) + j];
        }
    }
    for (int i = 1; i <= n; ++i) {
        for (int j = 1; j <= n; ++j) {
            std::cin >> inst.r_mat[i * (n + 1) + j];
        }
    }

    int m = 0;
    std::cin >> m;
    inst.edges.resize(m);
    inst.adj.resize(n + 1);
    inst.radj.resize(n + 1);
    for (int i = 0; i < m; ++i) {
        std::cin >> inst.edges[i].first >> inst.edges[i].second;
    }
    inst.left.resize(n + 1);
    inst.right.resize(n + 1);
    for (int i = 1; i <= n; ++i) {
        std::cin >> inst.left[i] >> inst.right[i];
    }

    tighten_and_compute_dag(inst);

    struct Weights {
        double gain, risk, smith, urg;
    };
    const Weights configs[] = {
        {0.0, 0.0, 1.0, 0.25},   // Min-cost Smith rule
        {0.0, 0.0, 0.2, 4.0},    // Tightest interval deadline first
        {1.0, 0.2, 1.5, 0.5},    // Balanced cost + gain
        {2.0, 0.3, 0.8, 0.4},    // Gain-focused
        {1.0, 1.5, 1.0, 0.5},    // Risk-averse balanced
        {0.5, 0.5, 2.5, 1.0},    // Budget-safe balanced
    };

    std::vector<int> best_order(n + 1);
    for (int i = 1; i <= n; ++i) best_order[i] = i;
    Eval best_eval;
    bool have_any_valid = false;

    for (const auto& cfg : configs) {
        std::vector<int> cand;
        if (!build_greedy(inst, cfg.gain, cfg.risk, cfg.smith, cfg.urg, cand)) continue;
        Eval ev = evaluate(inst, cand);
        local_improve(inst, cand, ev, deadline);
        if (ev.valid && (!have_any_valid || ev.points > best_eval.points)) {
            have_any_valid = true;
            best_eval = ev;
            best_order = std::move(cand);
        }
    }

    for (int k = 1; k <= n; ++k) {
        if (k > 1) std::cout << ' ';
        std::cout << best_order[k];
    }
    std::cout << '\n';
    return 0;
}
