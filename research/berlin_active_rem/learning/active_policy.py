"""Phase-aware online posterior-driven Masked PPO planner (ActivePolicy).

Strictly truth-free during deployment: uses only the UAV's own observed RSS
readings and the OSM building height map (zero unobserved RSS or emitter labels).
"""

from __future__ import annotations

import sys
from pathlib import Path
import numpy as np
import torch
from scipy.spatial.distance import cdist

from learning.actor import Actor
from dataset.splits import TEST_BLOCKS, TRAIN_BLOCKS
from dataset.build import block
from online.policy import SCALE


class Sensor:
    """Strictly causal tri-band RSS sensor querying only the UAV's current voxel coordinates."""

    def __init__(self, d: Path, pattern: str = "map*.npz") -> None:
        files = sorted(d.glob(pattern))
        self._radio = np.stack([np.load(f)["rss_dbm"] for f in files])

    def __call__(self, ids: np.ndarray, p: np.ndarray) -> np.ndarray:
        return self._radio[ids, :, *p.T]


def optimize(envs: list, model: torch.nn.Module, rng: np.random.Generator, epochs: int, checkpoint: str | Path) -> None:
    """Masked clipped PPO training loop using only online posterior rewards (zero ground-truth leakage)."""
    opt = torch.optim.Adam(model.parameters(), lr=0.003)
    for epoch in range(epochs):
        env = envs[epoch % len(envs)]
        n_maps = len(env.sensor._radio)
        z20 = np.where(env.space.nodes[:, 0] == 20)[0]
        pool = z20 if len(z20) >= n_maps else np.where(env.space.nodes[:, 0] >= 20)[0]
        start = rng.choice(pool, n_maps, False)
        data, _, _ = env.fly(model, start, np.arange(n_maps), True)
        x, m, a, r = [torch.stack(t) for t in zip(*data)]
        x = x.flatten(0, 1)
        m = m.flatten(0, 1)
        a = a.flatten()
        with torch.no_grad():
            old, val = model(x, m)
            logp = torch.distributions.Categorical(logits=old).log_prob(a)
            v = val.reshape(r.shape)
            adv = r - v
            for j in reversed(range(len(data) - 1)):
                adv[j] += 0.95 * (v[j + 1] + 0.92 * adv[j + 1])
            ret = (v + adv).flatten()
            adv = (adv.flatten() - adv.mean()) / (adv.std() + 1e-6)
        for _ in range(4):
            logits, value = model(x, m)
            dist = torch.distributions.Categorical(logits=logits)
            ratio = (dist.log_prob(a) - logp).exp()
            objective = torch.minimum(adv * ratio, adv * ratio.clamp(0.8, 1.2))
            loss = -objective.mean() + 0.12 * (value - ret).square().mean() - 0.01 * dist.entropy().mean()
            opt.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()
        if epoch % 4 == 3:
            print(epoch + 1, "reward", r.sum(0).mean().item(), "entropy", dist.entropy().mean().item(), flush=True)
    torch.save(model.state_dict(), checkpoint)


class ActivePolicy(Actor):
    def __init__(self) -> None:
        super().__init__(17)

    def forward(self, x: torch.Tensor, mask: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        logits, value = super().forward(x, mask)
        logits = 2.5 * torch.tanh(logits / 2.5) + 3.2 * x[..., 2] + 0.35 * x[..., 3] + 0.25 * x[..., 4]
        return logits.masked_fill(~mask, -1e8), value


class ActiveEnvironment:
    def __init__(
        self,
        i: int,
        sensor=None,
        device: str = "cuda",
        phi_start: float = 0.22,
        phi_span: float = 0.38,
        low_focus: float = 3.40,
        mid_focus: float = 1.25,
    ) -> None:
        d, s = block(i)
        self.space = s
        self.sensor = sensor if sensor is not None else Sensor(d, pattern="map*.npz")
        self.budget = round(len(s.nodes) * 0.05)
        self.device = device
        self.phi_start = phi_start
        self.phi_span = phi_span

        n = len(s.nodes)
        self.adj = np.zeros((n, 6), int)
        self.adj_valid = np.zeros((n, 6), dtype=np.float32)
        for j in range(n):
            ids = s.graph[j].indices[:6]
            self.adj[j] = j
            self.adj[j, : len(ids)] = ids
            self.adj_valid[j, : len(ids)] = 1.0
        self.adj_t = torch.tensor(self.adj, device=device, dtype=torch.long)
        self.adj_deg = torch.tensor(np.maximum(self.adj_valid.sum(1), 1.0), device=device, dtype=torch.float32)
        self.adj_mask_t = torch.tensor(self.adj_valid, device=device, dtype=torch.float32)

        z = s.nodes[:, 0]
        coords = s.nodes * SCALE
        dist = cdist(coords, coords)
        dg = dist / 30.0
        dl = dist / 16.0
        self.kernel_global = torch.tensor((1.0 + dg) * np.exp(-dg), device=device, dtype=torch.float32)
        self.kernel_local = torch.tensor((1.0 + dl) * np.exp(-dl), device=device, dtype=torch.float32)

        self.focus_global = torch.tensor(
            np.select(
                [z <= 8, (z == 12) | (z == 16), z == 20, (z == 26) | (z == 32), (z == 38) | (z == 44), z >= 50],
                [0.90, 0.70, 1.90, 1.60, 2.20, 1.50],
                default=1.0,
            ),
            device=device,
            dtype=torch.float32,
        )
        self.focus_local = torch.tensor(
            np.select(
                [z <= 8, z == 12, z == 16, z == 20, (z == 26) | (z == 32), (z == 38) | (z == 44), z >= 50],
                [low_focus, mid_focus, 0.85, 1.45, 1.50, 2.15, 1.60],
                default=1.0,
            ),
            device=device,
            dtype=torch.float32,
        )

    @torch.no_grad()
    def fly(self, model: ActivePolicy, start: np.ndarray, ids: np.ndarray, training: bool):
        nodes = self.space.nodes
        pos = start.copy()
        prev = pos.copy()
        b = len(start)
        n = len(nodes)
        row = np.arange(b)
        dev = self.device
        idx = torch.arange(b, device=dev)

        seen = np.zeros((b, n), bool)
        mean = torch.zeros((b, n, 3), device=dev)
        var_g = torch.ones((b, n), device=dev)
        var_l = torch.ones((b, n), device=dev)
        cols_g = torch.empty((b, n, self.budget), device=dev)
        cols_l = torch.empty((b, n, self.budget), device=dev)
        attention = torch.zeros((b, n), device=dev)

        data, path, samples = [], [], []
        for t in range(self.budget):
            p = nodes[pos]
            obs = self.sensor(ids, p)
            path.append(p.copy())
            samples.append(obs.copy())
            seen[row, pos] = True
            if t == self.budget - 1:
                break

            near = self.adj[pos]
            legal = (near != pos[:, None]) & ~seen[row[:, None], near]
            for r in np.flatnonzero(~legal.any(1)):
                queue = [pos[r]]
                visited = {pos[r]}
                for j in queue:
                    if not seen[r, j]:
                        near[r, 0] = j
                        legal[r, 0] = True
                        break
                    for k in self.adj[j]:
                        if k not in visited:
                            visited.add(k)
                            queue.append(k)

            y = torch.as_tensor(obs, dtype=torch.float32, device=dev)
            here = torch.as_tensor(pos, device=dev)
            nxt = torch.as_tensor(near, device=dev)
            ok = y.isfinite().all(1)
            if t == 0:
                mean[:] = torch.nan_to_num(y, nan=-60.0)[:, None, :]

            ug = cols_g[:, :, :t]
            kg = self.kernel_global[here]
            if t:
                kg = kg - torch.bmm(ug, ug[idx, here, :, None]).squeeze(-1)
            sd_g = (var_g[idx, here] + 0.045).sqrt()
            col_g = (kg / sd_g[:, None]) * ok[:, None]
            var_g = (var_g - col_g.square()).clamp_min(0.0)
            cols_g[:, :, t] = col_g

            ul = cols_l[:, :, :t]
            kl = self.kernel_local[here]
            if t:
                kl = kl - torch.bmm(ul, ul[idx, here, :, None]).squeeze(-1)
            sd_l = (var_l[idx, here] + 0.045).sqrt()
            col_l = (kl / sd_l[:, None]) * ok[:, None]
            residual = (y - mean[idx, here]).nan_to_num()
            mean += col_l[:, :, None] * (residual / sd_l[:, None])[:, None, :]
            var_l = (var_l - col_l.square()).clamp_min(0.0)
            cols_l[:, :, t] = col_l

            saliency = ((mean - mean.mean(1, keepdim=True)) / 5.0).amax(-1).clamp(0.0, 2.0)
            nb_mean = mean[:, self.adj_t]
            diff_nb = (nb_mean - mean[:, :, None, :]).abs().mean(-1) * self.adj_mask_t[None]
            online_grad = (diff_nb.sum(-1) / self.adj_deg[None] / 3.5).clamp(0.0, 2.0)
            surprise = (residual.abs().mean(1) / 5.0).clamp(0.0, 2.0)
            attention = (0.85 * attention + surprise[:, None] * self.kernel_local[here]).clamp_max(2.0)

            progress = t / self.budget
            phi = float(np.clip((progress - self.phi_start) / self.phi_span, 0.0, 1.0))

            ug_n = cols_g[:, :, : t + 1]
            cross_g = self.kernel_global[nxt] - torch.bmm(ug_n[idx[:, None], nxt], ug_n.transpose(1, 2))
            unc_g = var_g[idx[:, None], nxt]
            dec_g = cross_g.square() / (unc_g[:, :, None] + 0.045)
            gain_g = (dec_g * self.focus_global[None, None, :]).sum(-1) / 140.0

            ul_n = cols_l[:, :, : t + 1]
            cross_l = self.kernel_local[nxt] - torch.bmm(ul_n[idx[:, None], nxt], ul_n.transpose(1, 2))
            unc_l = var_l[idx[:, None], nxt]
            dec_l = cross_l.square() / (unc_l[:, :, None] + 0.045)
            w_local = self.focus_local[None, :] * (1.0 + 0.55 * saliency + 0.55 * online_grad + 0.85 * attention)
            gain_l = (dec_l * w_local[:, None, :]).sum(-1) / 48.0

            gain = (1.0 - 0.52 * phi) * gain_g + (0.22 + 0.78 * phi) * gain_l
            below_damp = 0.50 + 0.75 * phi
            z_near = nodes[near, 0]
            gain = gain * torch.as_tensor(
                np.where(z_near <= 8, below_damp, np.where(z_near <= 16, 0.78 + 0.22 * phi, 1.0)),
                device=dev,
                dtype=torch.float32,
            )

            relative = (mean[idx[:, None], nxt] - mean[idx, here, None]) / 6.0
            delta = (nodes[near] - p[:, None]) * SCALE / 9.375
            forward = ((p - nodes[prev]) * SCALE / 9.375)[:, None]
            features = torch.cat(
                [
                    gain_g[..., None],
                    gain_l[..., None],
                    gain[..., None],
                    saliency[idx[:, None], nxt, None],
                    online_grad[idx[:, None], nxt, None],
                    attention[idx[:, None], nxt, None],
                    unc_l[..., None],
                    relative.clamp(-2.0, 2.0),
                    residual[:, None].expand(-1, 6, -1).abs().clamp_max(10.0) / 10.0,
                ],
                dim=-1,
            ).cpu().numpy()
            geom = np.stack(
                [
                    nodes[near, 0] / 56.0,
                    delta[:, :, 0],
                    (forward * delta).sum(2),
                    np.full_like(delta[:, :, 0], progress),
                ],
                axis=-1,
            )
            x = torch.tensor(np.concatenate([features, geom], axis=2), dtype=torch.float32)
            mask = torch.tensor(legal)
            logits, _ = model(x, mask)
            a = torch.multinomial(logits.softmax(-1), 1).flatten() if training else logits.argmax(1)
            reward = x[row, a, 2].clamp_max(4.0) - 0.02 * x[row, a, 14].abs()
            data.append((x, mask, a, reward))
            prev, pos = pos, near[row, a.numpy()]

        return data, np.stack(path, 1), np.stack(samples, 1)


def load_active_policy(path: str | Path = "checkpoints/active_policy.pt") -> ActivePolicy:
    model = ActivePolicy()
    model.load_state_dict(torch.load(path, map_location="cpu", weights_only=True))
    return model.eval().requires_grad_(False)


def train(ckpt: str = "checkpoints/active_policy.pt", epochs: int = 120, device: str = "cuda:0", **env_kwargs) -> None:
    torch.manual_seed(640)
    for blk in TRAIN_BLOCKS:
        assert blk not in TEST_BLOCKS
    envs = [ActiveEnvironment(i, device=device, **env_kwargs) for i in TRAIN_BLOCKS]
    optimize(envs, ActivePolicy(), np.random.default_rng(640), epochs, ckpt)


if __name__ == "__main__":
    dev = sys.argv[1] if len(sys.argv) > 1 else "cuda:0"
    ep = int(sys.argv[2]) if len(sys.argv) > 2 else 120
    train(epochs=ep, device=dev)
