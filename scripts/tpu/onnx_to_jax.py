"""Minimal ONNX-to-JAX evaluator for pyannote-segmentation-3.0 and NeMo TitaNet-Small."""

from __future__ import annotations

import jax
import jax.numpy as jnp
import numpy as np
import onnx
from onnx import numpy_helper

_ONNX_DTYPE = {
    1: jnp.float32,
    2: jnp.uint8,
    3: jnp.int8,
    6: jnp.int32,
    7: jnp.int64,
    9: jnp.bool_,
    10: jnp.float16,
    11: jnp.float32,  # map float64 -> float32 on TPU
    16: jnp.bfloat16,
}


def _attr(node, name, default=None):
    for a in node.attribute:
        if a.name == name:
            if a.type == onnx.AttributeProto.INT:
                return int(a.i)
            if a.type == onnx.AttributeProto.FLOAT:
                return float(a.f)
            if a.type == onnx.AttributeProto.STRING:
                return a.s.decode()
            if a.type == onnx.AttributeProto.INTS:
                return [int(x) for x in a.ints]
            if a.type == onnx.AttributeProto.TENSOR:
                return numpy_helper.to_array(a.t)
            if a.type == onnx.AttributeProto.GRAPH:
                return a.g
    return default


def _is_static(x):
    return isinstance(x, (np.ndarray, np.generic, int, float, bool))


def _to_py_int(x):
    if isinstance(x, (int, np.integer)):
        return int(x)
    return int(np.asarray(x).item())


def _lstm_dir(x_seq, w, r, b, h0, c0, hidden_size, reverse=False):
    # x_seq: (T, B, I), w: (4*H, I), r: (4*H, H), b: (8*H,)
    # ONNX gate order: i, o, f, c
    T, B, _ = x_seq.shape
    w_t = jnp.transpose(w)  # (I, 4H)
    r_t = jnp.transpose(r)  # (H, 4H)
    b_sum = b[: 4 * hidden_size] + b[4 * hidden_size :]  # (4H,)
    # Precompute x @ W^T + b across all timesteps in one matmul
    xw = jnp.matmul(x_seq, w_t) + b_sum  # (T, B, 4H)
    if reverse:
        xw = xw[::-1]

    def step(carry, x_t):
        h, c = carry
        gates = x_t + jnp.matmul(h, r_t)
        i, o, f, g = jnp.split(gates, 4, axis=-1)
        i = jax.nn.sigmoid(i)
        o = jax.nn.sigmoid(o)
        f = jax.nn.sigmoid(f)
        g = jnp.tanh(g)
        c_next = f * c + i * g
        h_next = o * jnp.tanh(c_next)
        return (h_next, c_next), h_next

    (h_last, c_last), ys = jax.lax.scan(step, (h0, c0), xw)
    if reverse:
        ys = ys[::-1]
    return ys, h_last, c_last


def load_onnx_model(path: str, dtype=jnp.float32):
    model = onnx.load(path)
    inits = {}
    for init in model.graph.initializer:
        arr = numpy_helper.to_array(init)
        if np.issubdtype(arr.dtype, np.floating):
            inits[init.name] = jnp.asarray(arr, dtype=dtype)
        else:
            inits[init.name] = arr

    def eval_graph(graph, env, dtype=dtype):
        for node in graph.node:
            op = node.op_type
            ins = [env[name] if name else None for name in node.input]

            if op == "Constant":
                val = _attr(node, "value")
                if np.issubdtype(val.dtype, np.floating):
                    out = jnp.asarray(val, dtype=dtype)
                else:
                    out = val
                env[node.output[0]] = out
                continue

            if op == "Identity":
                env[node.output[0]] = ins[0]
            elif op == "Cast":
                to = _attr(node, "to")
                dt = _ONNX_DTYPE[to]
                if _is_static(ins[0]):
                    np_dt = {6: np.int32, 7: np.int64, 9: np.bool_, 1: np.float32}.get(to)
                    if np_dt is not None:
                        env[node.output[0]] = np.asarray(ins[0], dtype=np_dt)
                        continue
                env[node.output[0]] = jnp.asarray(ins[0], dtype=dtype if dt == jnp.float32 else dt)
            elif op == "Shape":
                env[node.output[0]] = np.array(ins[0].shape, dtype=np.int64)
            elif op == "Gather":
                data, indices = ins[0], ins[1]
                axis = _attr(node, "axis", 0)
                if _is_static(data) and _is_static(indices):
                    env[node.output[0]] = np.take(
                        np.asarray(data), np.asarray(indices, dtype=np.int64), axis=axis
                    )
                else:
                    env[node.output[0]] = jnp.take(
                        jnp.asarray(data), jnp.asarray(indices, dtype=jnp.int32), axis=axis
                    )
            elif op == "Unsqueeze":
                axes = _attr(node, "axes")
                if axes is None and len(ins) > 1 and ins[1] is not None:
                    axes = [int(x) for x in np.asarray(ins[1]).reshape(-1)]
                x = ins[0]
                if _is_static(x):
                    x = np.asarray(x)
                    for ax in sorted(axes):
                        x = np.expand_dims(x, axis=ax)
                    env[node.output[0]] = x
                else:
                    for ax in sorted(axes):
                        x = jnp.expand_dims(x, axis=ax)
                    env[node.output[0]] = x
            elif op == "Squeeze":
                axes = _attr(node, "axes")
                if axes is None and len(ins) > 1 and ins[1] is not None:
                    axes = tuple(int(x) for x in np.asarray(ins[1]).reshape(-1))
                elif axes is not None:
                    axes = tuple(axes)
                x = ins[0]
                if _is_static(x):
                    env[node.output[0]] = np.squeeze(np.asarray(x), axis=axes)
                else:
                    env[node.output[0]] = jnp.squeeze(x, axis=axes)
            elif op == "Concat":
                axis = _attr(node, "axis", 0)
                if all(_is_static(x) for x in ins):
                    env[node.output[0]] = np.concatenate([np.asarray(x) for x in ins], axis=axis)
                else:
                    env[node.output[0]] = jnp.concatenate([jnp.asarray(x) for x in ins], axis=axis)
            elif op == "Slice":
                data = ins[0]
                starts = [int(x) for x in np.asarray(ins[1]).reshape(-1)]
                ends = [int(x) for x in np.asarray(ins[2]).reshape(-1)]
                axes = (
                    [int(x) for x in np.asarray(ins[3]).reshape(-1)]
                    if len(ins) > 3 and ins[3] is not None
                    else list(range(len(starts)))
                )
                steps = (
                    [int(x) for x in np.asarray(ins[4]).reshape(-1)]
                    if len(ins) > 4 and ins[4] is not None
                    else [1] * len(starts)
                )
                sl = [slice(None)] * data.ndim
                for ax, st, en, sp in zip(axes, starts, ends, steps):
                    # clamp large int64 sentinels
                    if en > data.shape[ax] and sp > 0:
                        en = data.shape[ax]
                    sl[ax] = slice(st, en, sp)
                env[node.output[0]] = data[tuple(sl)]
            elif op == "Reshape":
                shape = tuple(
                    ins[0].shape[i] if int(x) == 0 else int(x)
                    for i, x in enumerate(np.asarray(ins[1]).reshape(-1))
                )
                if _is_static(ins[0]):
                    env[node.output[0]] = np.reshape(ins[0], shape)
                else:
                    env[node.output[0]] = jnp.reshape(ins[0], shape)
            elif op == "Transpose":
                perm = _attr(node, "perm")
                if isinstance(ins[0], np.ndarray):
                    env[node.output[0]] = np.transpose(ins[0], perm)
                else:
                    env[node.output[0]] = jnp.transpose(ins[0], perm)
            elif op == "Expand":
                req = tuple(int(x) for x in np.asarray(ins[1]).reshape(-1))
                src_shape = np.asarray(ins[0]).shape if _is_static(ins[0]) else ins[0].shape
                shape = np.broadcast_shapes(src_shape, req)
                if _is_static(ins[0]):
                    env[node.output[0]] = np.broadcast_to(ins[0], shape)
                else:
                    env[node.output[0]] = jnp.broadcast_to(ins[0], shape)
            elif op == "Tile":
                reps = tuple(int(x) for x in np.asarray(ins[1]).reshape(-1))
                env[node.output[0]] = jnp.tile(jnp.asarray(ins[0]), reps)
            elif op == "ConstantOfShape":
                shape = tuple(int(x) for x in np.asarray(ins[0]).reshape(-1))
                val = _attr(node, "value")
                fill = val.reshape(-1)[0] if val is not None else np.float32(0.0)
                if np.issubdtype(np.asarray(fill).dtype, np.integer):
                    env[node.output[0]] = np.full(shape, fill, dtype=np.asarray(fill).dtype)
                else:
                    env[node.output[0]] = jnp.full(shape, fill, dtype=dtype)
            elif op == "Range":
                st, en, sp = _to_py_int(ins[0]), _to_py_int(ins[1]), _to_py_int(ins[2])
                env[node.output[0]] = np.arange(st, en, sp, dtype=np.int64)
            elif op == "Equal":
                if _is_static(ins[0]) and _is_static(ins[1]):
                    env[node.output[0]] = np.equal(ins[0], ins[1])
                else:
                    env[node.output[0]] = jnp.equal(jnp.asarray(ins[0]), jnp.asarray(ins[1]))
            elif op == "Less":
                if _is_static(ins[0]) and _is_static(ins[1]):
                    env[node.output[0]] = np.less(ins[0], ins[1])
                else:
                    env[node.output[0]] = jnp.less(jnp.asarray(ins[0]), jnp.asarray(ins[1]))
            elif op == "Not":
                if _is_static(ins[0]):
                    env[node.output[0]] = np.logical_not(ins[0])
                else:
                    env[node.output[0]] = jnp.logical_not(ins[0])
            elif op == "Where":
                if all(_is_static(x) for x in ins):
                    env[node.output[0]] = np.where(ins[0], ins[1], ins[2])
                else:
                    env[node.output[0]] = jnp.where(
                        jnp.asarray(ins[0]), jnp.asarray(ins[1]), jnp.asarray(ins[2])
                    )
            elif op == "Add":
                if _is_static(ins[0]) and _is_static(ins[1]):
                    env[node.output[0]] = np.asarray(ins[0]) + np.asarray(ins[1])
                else:
                    env[node.output[0]] = jnp.asarray(ins[0]) + jnp.asarray(ins[1])
            elif op == "Sub":
                if _is_static(ins[0]) and _is_static(ins[1]):
                    env[node.output[0]] = np.asarray(ins[0]) - np.asarray(ins[1])
                else:
                    env[node.output[0]] = jnp.asarray(ins[0]) - jnp.asarray(ins[1])
            elif op == "Mul":
                if _is_static(ins[0]) and _is_static(ins[1]):
                    env[node.output[0]] = np.asarray(ins[0]) * np.asarray(ins[1])
                else:
                    env[node.output[0]] = jnp.asarray(ins[0]) * jnp.asarray(ins[1])
            elif op == "Div":
                if (
                    _is_static(ins[0])
                    and _is_static(ins[1])
                    and np.issubdtype(np.asarray(ins[0]).dtype, np.integer)
                ):
                    env[node.output[0]] = np.asarray(ins[0]) // np.asarray(ins[1])
                else:
                    env[node.output[0]] = jnp.asarray(ins[0]) / jnp.asarray(ins[1])
            elif op == "Pow":
                env[node.output[0]] = jnp.power(jnp.asarray(ins[0]), jnp.asarray(ins[1]))
            elif op == "Abs":
                env[node.output[0]] = jnp.abs(jnp.asarray(ins[0]))
            elif op == "Sqrt":
                env[node.output[0]] = jnp.sqrt(jnp.asarray(ins[0]))
            elif op == "Clip":
                lo = ins[1] if len(ins) > 1 and ins[1] is not None else -jnp.inf
                hi = ins[2] if len(ins) > 2 and ins[2] is not None else jnp.inf
                env[node.output[0]] = jnp.clip(jnp.asarray(ins[0]), lo, hi)
            elif op == "Relu":
                env[node.output[0]] = jax.nn.relu(ins[0])
            elif op == "LeakyRelu":
                alpha = _attr(node, "alpha", 0.01)
                env[node.output[0]] = jax.nn.leaky_relu(ins[0], negative_slope=alpha)
            elif op == "Sigmoid":
                env[node.output[0]] = jax.nn.sigmoid(ins[0])
            elif op == "Tanh":
                env[node.output[0]] = jnp.tanh(ins[0])
            elif op == "Softmax":
                axis = _attr(node, "axis", -1)
                env[node.output[0]] = jax.nn.softmax(ins[0], axis=axis)
            elif op == "LogSoftmax":
                axis = _attr(node, "axis", -1)
                env[node.output[0]] = jax.nn.log_softmax(ins[0], axis=axis)
            elif op == "ReduceSum":
                axes = _attr(node, "axes")
                if axes is None and len(ins) > 1 and ins[1] is not None:
                    axes = tuple(int(x) for x in np.asarray(ins[1]).reshape(-1))
                elif axes is not None:
                    axes = tuple(axes)
                keepdims = bool(_attr(node, "keepdims", 1))
                env[node.output[0]] = jnp.sum(jnp.asarray(ins[0]), axis=axes, keepdims=keepdims)
            elif op == "MatMul":
                env[node.output[0]] = jnp.matmul(jnp.asarray(ins[0]), jnp.asarray(ins[1]))
            elif op == "Conv":
                x, w = jnp.asarray(ins[0], dtype=dtype), jnp.asarray(ins[1], dtype=dtype)
                tmask = env.get("__time_mask__")
                if tmask is not None and x.ndim == 3 and x.shape[-1] == tmask.shape[-1]:
                    x = x * tmask.astype(
                        x.dtype
                    )  # exact-length behaviour: zero padding at every conv
                b = (
                    jnp.asarray(ins[2], dtype=dtype)
                    if len(ins) > 2 and ins[2] is not None
                    else None
                )
                strides = tuple(_attr(node, "strides", [1] * (x.ndim - 2)))
                dilations = tuple(_attr(node, "dilations", [1] * (x.ndim - 2)))
                pads_raw = _attr(node, "pads", [0] * (2 * (x.ndim - 2)))
                n_sp = x.ndim - 2
                padding = [(pads_raw[i], pads_raw[i + n_sp]) for i in range(n_sp)]
                group = _attr(node, "group", 1)
                dn = ("NCW", "OIW", "NCW") if n_sp == 1 else ("NCHW", "OIHW", "NCHW")
                y = jax.lax.conv_general_dilated(
                    x,
                    w,
                    window_strides=strides,
                    padding=padding,
                    rhs_dilation=dilations,
                    feature_group_count=group,
                    dimension_numbers=dn,
                )
                if b is not None:
                    y = y + b.reshape((1, -1) + (1,) * n_sp)
                env[node.output[0]] = y
            elif op == "MaxPool":
                x = jnp.asarray(ins[0], dtype=dtype)
                n_sp = x.ndim - 2
                ks = _attr(node, "kernel_shape")
                st = _attr(node, "strides", [1] * n_sp)
                pads_raw = _attr(node, "pads", [0] * (2 * n_sp))
                win = (1, 1) + tuple(ks)
                strides = (1, 1) + tuple(st)
                padding = [(0, 0), (0, 0)] + [
                    (pads_raw[i], pads_raw[i + n_sp]) for i in range(n_sp)
                ]
                env[node.output[0]] = jax.lax.reduce_window(
                    x,
                    -jnp.inf,
                    jax.lax.max,
                    window_dimensions=win,
                    window_strides=strides,
                    padding=padding,
                )
            elif op == "InstanceNormalization":
                x, scale, bias = (
                    jnp.asarray(ins[0], dtype=dtype),
                    jnp.asarray(ins[1], dtype=dtype),
                    jnp.asarray(ins[2], dtype=dtype),
                )
                eps = _attr(node, "epsilon", 1e-5)
                axes = tuple(range(2, x.ndim))
                mean = jnp.mean(x, axis=axes, keepdims=True)
                var = jnp.var(x, axis=axes, keepdims=True)
                norm = (x - mean) / jnp.sqrt(var + eps)
                shape = (1, -1) + (1,) * (x.ndim - 2)
                env[node.output[0]] = norm * scale.reshape(shape) + bias.reshape(shape)
            elif op == "BatchNormalization":
                x = jnp.asarray(ins[0], dtype=dtype)
                scale = jnp.asarray(ins[1], dtype=dtype)
                b = jnp.asarray(ins[2], dtype=dtype)
                mean = jnp.asarray(ins[3], dtype=dtype)
                var = jnp.asarray(ins[4], dtype=dtype)
                eps = _attr(node, "epsilon", 1e-5)
                shape = (1, -1) + (1,) * (x.ndim - 2)
                env[node.output[0]] = (
                    (x - mean.reshape(shape)) / jnp.sqrt(var.reshape(shape) + eps)
                ) * scale.reshape(shape) + b.reshape(shape)
            elif op == "LSTM":
                x_seq = jnp.asarray(ins[0], dtype=dtype)
                w = jnp.asarray(ins[1], dtype=dtype)
                r = jnp.asarray(ins[2], dtype=dtype)
                b = jnp.asarray(ins[3], dtype=dtype)
                h0 = jnp.asarray(ins[5], dtype=dtype)
                c0 = jnp.asarray(ins[6], dtype=dtype)
                H = _attr(node, "hidden_size")
                direction = _attr(node, "direction", "forward")
                if direction == "bidirectional":
                    y_f, hf, cf = _lstm_dir(x_seq, w[0], r[0], b[0], h0[0], c0[0], H, reverse=False)
                    y_b, hb, cb = _lstm_dir(x_seq, w[1], r[1], b[1], h0[1], c0[1], H, reverse=True)
                    y = jnp.stack([y_f, y_b], axis=1)  # (T, 2, B, H)
                    h_last = jnp.stack([hf, hb], axis=0)
                    c_last = jnp.stack([cf, cb], axis=0)
                else:
                    y_f, hf, cf = _lstm_dir(
                        x_seq, w[0], r[0], b[0], h0[0], c0[0], H, reverse=(direction == "reverse")
                    )
                    y = jnp.expand_dims(y_f, axis=1)
                    h_last = jnp.expand_dims(hf, axis=0)
                    c_last = jnp.expand_dims(cf, axis=0)
                if node.output[0]:
                    env[node.output[0]] = y
                if len(node.output) > 1 and node.output[1]:
                    env[node.output[1]] = h_last
                if len(node.output) > 2 and node.output[2]:
                    env[node.output[2]] = c_last
            elif op == "If":
                then_b = _attr(node, "then_branch")
                else_b = _attr(node, "else_branch")
                if isinstance(ins[0], (np.ndarray, bool, np.bool_)):
                    branch = then_b if bool(np.asarray(ins[0]).item()) else else_b
                    sub_env = dict(env)
                    eval_graph(branch, sub_env, dtype=dtype)
                    for o_outer, o_inner in zip(node.output, branch.output):
                        env[o_outer] = sub_env[o_inner.name]
                else:

                    def _run_branch(b):
                        sub_env = dict(env)
                        eval_graph(b, sub_env, dtype=dtype)
                        return tuple(sub_env[o.name] for o in b.output)

                    outs = jax.lax.cond(
                        jnp.asarray(ins[0], dtype=jnp.bool_),
                        lambda: _run_branch(then_b),
                        lambda: _run_branch(else_b),
                    )
                    for o_outer, val in zip(node.output, outs):
                        env[o_outer] = val
            else:
                raise NotImplementedError(f"Unsupported ONNX op: {op}")

    def forward(**inputs):
        env = dict(inits)
        env.update(inputs)
        if "length" in inputs and "audio_signal" in inputs:
            T = inputs["audio_signal"].shape[-1]
            env["__time_mask__"] = (
                jnp.arange(T)[None, :] < jnp.asarray(inputs["length"])[:, None]
            )[:, None, :]
        eval_graph(model.graph, env, dtype=dtype)
        return tuple(env[o.name] for o in model.graph.output)

    return forward
