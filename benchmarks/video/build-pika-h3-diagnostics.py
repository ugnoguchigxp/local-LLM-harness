#!/usr/bin/env python3
"""Build a diagnostic CLI using unchanged existing HIP objects and an isolated video object."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shlex
import shutil
import subprocess

HELPERS = r'''
    static void save_h3_diagnostic_latent(const char* path, const sd::Tensor<float>& tensor) {
        if (path == nullptr || path[0] == '\0') return;
        if (std::filesystem::exists(path)) throw std::runtime_error("diagnostic latent already exists");
        std::ofstream file(path, std::ios::binary);
        const std::string name = "pika_h3_packed_latent";
        int32_t dims = static_cast<int32_t>(tensor.dim());
        int32_t length = static_cast<int32_t>(name.size());
        int32_t type = GGML_TYPE_F32;
        file.write(reinterpret_cast<const char*>(&dims), sizeof(dims));
        file.write(reinterpret_cast<const char*>(&length), sizeof(length));
        file.write(reinterpret_cast<const char*>(&type), sizeof(type));
        for (auto axis : tensor.shape()) {
            int32_t size = static_cast<int32_t>(axis);
            file.write(reinterpret_cast<const char*>(&size), sizeof(size));
        }
        file.write(name.data(), name.size());
        file.write(reinterpret_cast<const char*>(tensor.data()), tensor.numel() * sizeof(float));
        if (!file.good()) throw std::runtime_error("failed to save diagnostic latent");
        LOG_INFO("H3 diagnostic latent saved to %s", path);
    }
'''

DIAGNOSTIC_BRANCH = r'''
        // The roundtrip encodes/decodes a known image without evaluating the DiT.
        const char* roundtrip = std::getenv("LARM_H3_VAE_ROUNDTRIP");
        const char* replay = std::getenv("LARM_H3_REPLAY_LATENT");
        if (sd_version_is_minimax_h3(sd->version) && (roundtrip || replay)) {
            sd::Tensor<float> latent;
            if (replay) {
                latent = sd::load_tensor_from_file_as_tensor<float>(replay);
                LOG_INFO("H3 diagnostic: replaying saved latent; no DiT evaluation");
            } else {
                if (sd_vid_gen_params->init_image.data == nullptr) {
                    LOG_ERROR("H3 VAE roundtrip requires --init-img");
                    return false;
                }
                auto pixels = sd_image_to_tensor(sd_vid_gen_params->init_image, request.width, request.height);
                latent = sd->encode_first_stage(pixels);
                LOG_INFO("H3 diagnostic: VAE image roundtrip; no DiT evaluation");
            }
            if (latent.empty()) return false;
            save_h3_diagnostic_latent(std::getenv("LARM_H3_SAVE_LATENT"), latent);
            // A video-VAE still is the first latent of a five-latent clip.
            // Decoding a lone video latent changes temporal RoPE and gives a misleading roundtrip.
            if (roundtrip && latent.dim() == 5 && latent.shape()[2] == 1) {
                auto first = latent;
                for (int i = 1; i < 5; ++i) latent = sd::ops::concat(latent, first, 2);
            }
            sd_image_t* result = nullptr;
            if (roundtrip) {
                // Decode precisely five latent copies, without the outer temporal chunk planner
                // adding two more copies; the first real pixel frame follows three padding frames.
                auto raw = sd->first_stage_model->diffusion_to_vae_latents(latent);
                auto tiling = sd->first_stage_model->resolve_tiling_params(sd->vae_tiling_params);
                auto pixels = sd->first_stage_model->VAE::decode(sd->n_threads, raw, tiling, true);
                if (pixels.empty() || pixels.shape()[2] < 4) return false;
                pixels = sd::ops::slice(pixels, 2, 3, 4);
                result = static_cast<sd_image_t*>(calloc(1, sizeof(sd_image_t)));
                if (!result) return false;
                result[0] = tensor_to_sd_image(pixels, 0);
                if (num_frames_out) *num_frames_out = 1;
            } else {
                result = decode_video_outputs(sd, request, latent, num_frames_out);
            }
            if (result == nullptr) return false;
            if (roundtrip && num_frames_out && *num_frames_out > 1) {
                for (int i = 1; i < *num_frames_out; ++i) free(result[i].data);
                *num_frames_out = 1;
            }
            if (frames_out) *frames_out = result;
            if (audio_out) *audio_out = nullptr;
            if (replay && audio_out && sd->audio_vae_model) {
                int audio_length = get_minimax_h3_num_audio_latents(request.frames, request.fps);
                auto audio_latent = unpack_minimax_h3_audio_latent(latent, audio_length, sd->get_latent_channel());
                auto waveform = sd->decode_ltx_audio_latent(audio_latent);
                if (!waveform.empty()) *audio_out = waveform_to_sd_audio(sd, waveform);
            }
            if (info_out) {
                *info_out = info;
                (*info_out)["diagnostic"] = replay ? "latent_replay" : "vae_roundtrip";
            }
            return true;
        }
'''


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--build", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--finite-guard", action="store_true")
    args = parser.parse_args()
    source, build, output = args.source.resolve(), args.build.resolve(), args.output.resolve()
    if output.exists():
        raise RuntimeError("choose a new diagnostic build directory")
    output.mkdir(parents=True)
    original = source / "src/pipeline/video.cpp"
    text = original.read_text()
    text = text.replace("#include <cstdlib>", "#include <cstdlib>\n#include <fstream>\n#include <filesystem>", 1)
    anchor = "    static bool hires_upscaler_is_latent_interpolation"
    assert text.count(anchor) == 1
    text = text.replace(anchor, HELPERS + "\n" + anchor, 1)
    anchor = "        bool latent_upscale_enabled     = request.hires.enabled;"
    assert text.count(anchor) == 1
    text = text.replace(anchor, DIAGNOSTIC_BRANCH + "\n" + anchor, 1)
    anchor = "        LOG_INFO(\"sampling completed, taking %.2fs\", (sampling_end - sampling_start) * 1.0f / 1000);"
    assert text.count(anchor) == 1
    text = text.replace(anchor, anchor + '\n        save_h3_diagnostic_latent(std::getenv("LARM_H3_SAVE_LATENT"), final_latent);', 1)
    patched = output / "video.cpp"
    patched.write_text(text)
    entries = json.loads((build / "compile_commands.json").read_text())
    entry = next(c for c in entries if Path(c["file"]) == original)
    command = shlex.split(entry["command"])
    command[command.index("-o") + 1] = str(output / "video.cpp.o")
    command[command.index("-c") + 1] = str(patched)
    command.extend(["-I" + str(source / "src/pipeline")])
    subprocess.run(command, cwd=build, check=True)
    library = output / "libstable-diffusion.a"
    shutil.copyfile(build / "libstable-diffusion.a", library)
    subprocess.run(["/opt/rocm/llvm/bin/llvm-ar", "r", str(library), str(output / "video.cpp.o")], check=True)
    guard_manifest = None
    if args.finite_guard:
        original_header = source / "src/runtime/denoiser.hpp"
        header = original_header.read_text()
        start = header.index("static sd::Tensor<float> sample_lcm(")
        stop = header.index("static sd::Tensor<float> sample_ipndm(", start)
        section = header[start:stop]
        anchor = "        x = std::move(denoised_opt.pred);"
        assert section.count(anchor) == 1
        check = r'''
        int64_t finite_count = 0;
        float max_abs = 0.f;
        for (int64_t j = 0; j < denoised_opt.pred.numel(); ++j) {
            const float value = denoised_opt.pred[j];
            if (std::isfinite(value)) { ++finite_count; max_abs = std::max(max_abs, std::abs(value)); }
        }
        LOG_INFO("Pika LCM step %d/%d finite=%lld/%lld max_abs=%g", i + 1, steps,
                 (long long)finite_count, (long long)denoised_opt.pred.numel(), max_abs);
        if (finite_count != denoised_opt.pred.numel()) {
            LOG_ERROR("nonfinite denoised latent; stop before VAE");
            return {};
        }
'''
        section = section.replace(anchor, check + anchor, 1)
        header = header[:start] + section + header[stop:]
        start = header.index("static sd::Tensor<float> sample_euler(")
        stop = header.index("static sd::Tensor<float> sample_heun(", start)
        section = header[start:stop]
        anchor = "        sd::Tensor<float> denoised = std::move(denoised_opt.pred);"
        assert section.count(anchor) == 1
        section = section.replace(anchor, check.replace("Pika LCM", "H3 Euler") + anchor, 1)
        patched_header = output / "runtime/denoiser.hpp"
        patched_header.parent.mkdir()
        patched_header.write_text(header[:start] + section + header[stop:])
        engine_source = source / "src/pipeline/diffusion_engine.cpp"
        entry = next(c for c in entries if Path(c["file"]) == engine_source)
        engine_command = shlex.split(entry["command"])
        engine_command.insert(1, "-I" + str(output))
        engine_command[engine_command.index("-o") + 1] = str(output / "diffusion_engine.cpp.o")
        subprocess.run(engine_command, cwd=build, check=True)
        subprocess.run(["/opt/rocm/llvm/bin/llvm-ar", "r", str(library), str(output / "diffusion_engine.cpp.o")], check=True)
        guard_manifest = {"originalHeaderSha256": sha(original_header),
                          "patchedHeaderSha256": sha(patched_header), "command": engine_command,
                          "samplers": ["lcm", "euler"]}
    commands = subprocess.check_output(["ninja", "-t", "commands", "bin/sd-cli"], cwd=build, text=True)
    link = commands.splitlines()[-1].removeprefix(": && ").removesuffix(" && :")
    link_args = shlex.split(link)
    link_args[link_args.index("-o") + 1] = str(output / "sd-cli")
    link_args = [str(library) if arg == "libstable-diffusion.a" else arg for arg in link_args]
    subprocess.run(link_args, cwd=build, check=True)
    manifest = {"sourceRevision": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip(),
                "sourceStatus": subprocess.check_output(["git", "status", "--porcelain"], cwd=source, text=True),
                "originalVideoSha256": sha(original), "patchedVideoSha256": sha(patched),
                "originalBinarySha256": sha(build / "bin/sd-cli"),
                "diagnosticBinarySha256": sha(output / "sd-cli"),
                "finiteGuard": guard_manifest,
                "compileCommand": command, "linkCommand": link_args,
                "changes": ["optional VAE-only roundtrip", "optional saved latent replay", "optional latent saving before decode"],
                "productionOrOriginalFilesModified": False}
    (output / "build-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(json.dumps(manifest), flush=True)


if __name__ == "__main__":
    main()
