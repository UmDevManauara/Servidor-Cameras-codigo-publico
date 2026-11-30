#!/usr/bin/env python3
from pathlib import Path

import numpy as np
import onnx
from onnx import helper, numpy_helper


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "models" / "yolo11n_b3_640.onnx"
TARGET = ROOT / "triton_dynamic" / "yolo11n_dynamic_raw_input.onnx"


def main() -> None:
    model = onnx.load(SOURCE)
    input_name = model.graph.input[0].name
    scaled_name = f"{input_name}_scaled_0_1"

    for node in model.graph.node:
        for index, name in enumerate(node.input):
            if name == input_name:
                node.input[index] = scaled_name

    scale_name = "youmart_input_scale_1_over_255"
    scale = numpy_helper.from_array(np.array([1.0 / 255.0], dtype=np.float32), scale_name)
    normalize = helper.make_node(
        "Mul",
        inputs=[input_name, scale_name],
        outputs=[scaled_name],
        name="YoumartNormalizeInput",
    )
    model.graph.initializer.append(scale)
    model.graph.node.insert(0, normalize)
    onnx.checker.check_model(model)
    onnx.save(model, TARGET)
    print(f"ONNX com normalizacao interna criado: {TARGET}")


if __name__ == "__main__":
    main()
