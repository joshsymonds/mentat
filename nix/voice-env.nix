# Python environment for the LiveKit voice agent.
#
# livekit-agents 1.9.x and most of the LiveKit Python family are either absent
# from nixpkgs or pinned older than the agent line accepts, so they are built
# here from upstream wheels. The OpenTelemetry family and OpenAI client are here
# for the same reason. Everything else comes from nixpkgs.
#
# Wheels, not sdists, on purpose: the rtc SDK ships a prebuilt Rust FFI object,
# blingfire/local-inference ship prebuilt C++ extensions, and the pure-Python
# packages are pinned to exact upstream releases. Building the native packages
# from source means vendoring extra toolchains to arrive at the same bytes.
{ pkgs }:

let
  # livekit-api 2 requires newer JWT and HTTP dependencies. Keep aiohttp
  # and its transitive dependencies on the same multidict build.
  py = pkgs.python3Packages;
  livekitPy = py.overrideScope (_: _: {
    inherit multidict pyjwt;
  });

  # Several wheels below are cp314 ABI-tagged. Nothing downstream would
  # explain a bare ImportError if nixpkgs' default interpreter moved, so say it
  # here instead.
  pythonVersionOk =
    pkgs.lib.assertMsg (py.python.pythonVersion == "3.14")
      "voice-env pins cp314 wheels; nixpkgs python3 is ${py.python.pythonVersion}. Re-pin the ABI-tagged wheels in nix/voice-env.nix.";

  # PyPI's wheel filenames use the underscored distribution name, which differs
  # from the package name for nearly everything here, hence `wheelName`.
  # Remaining attrs pass through to buildPythonPackage untouched.
  wheelPackage =
    {
      wheelName,
      version,
      hash,
      python ? "py3",
      abi ? "none",
      platform ? "any",
      ...
    }@args:
    py.buildPythonPackage (
      (builtins.removeAttrs args [
        "wheelName"
        "hash"
        "python"
        "abi"
        "platform"
      ])
      // {
        format = "wheel";
        src = py.fetchPypi {
          inherit
            version
            python
            abi
            platform
            hash
            ;
          pname = wheelName;
          format = "wheel";
          dist = python;
        };
      }
    );

  # Prebuilt native objects link only against libc and the gcc runtime
  # (verified with `patchelf --print-needed`), so autoPatchelfHook plus the
  # C++ standard library is the whole story.
  nativeWheel = {
    nativeBuildInputs = [ pkgs.autoPatchelfHook ];
    buildInputs = [ pkgs.stdenv.cc.cc.lib ];
  };

  multidict = wheelPackage (nativeWheel // {
    pname = "multidict";
    wheelName = "multidict";
    version = "6.9.1";
    hash = "sha256-tpZRcyxkr7aR5QzcM4fK4wXg7v+IBP4+POIDh2SUkyo=";
    python = "cp314";
    abi = "cp314";
    platform = "manylinux2014_x86_64.manylinux_2_17_x86_64.manylinux_2_28_x86_64";
  });

  pyjwt = wheelPackage {
    pname = "pyjwt";
    wheelName = "pyjwt";
    version = "2.15.1";
    hash = "sha256-QtWdYx93aKECimTH/1gam/dRmATa+R/FtsVuMO7F4ZM=";
  };

  httpcore2 = wheelPackage {
    pname = "httpcore2";
    wheelName = "httpcore2";
    version = "2.18.1";
    hash = "sha256-fvoqK7buHEmYWSdiUuZQg7esQ0+Xgalsmm1xeLnuwlI=";
    dependencies = [ py.h11 livekitPy.truststore ];
  };

  httpx2 = wheelPackage {
    pname = "httpx2";
    wheelName = "httpx2";
    version = "2.18.1";
    hash = "sha256-ckErPSSRtgKH7Q0mGxl+OxuIQhKiBUklzEhqjz2Hg3I=";
    dependencies = [ py.anyio httpcore2 py.idna livekitPy.truststore ];
  };

  jiter = wheelPackage (nativeWheel // {
    pname = "jiter";
    wheelName = "jiter";
    version = "0.16.0";
    hash = "sha256-SQYP1wc3+tWdM7qdzA2DJH3J53GH3iYFOhnBbJ8yvWk=";
    python = "cp314";
    abi = "cp314";
    platform = "manylinux_2_17_x86_64.manylinux2014_x86_64";
  });

  # --- OpenTelemetry -------------------------------------------------------
  #
  # nixpkgs is on 1.34; livekit-agents needs >=1.45,<1.46 and imports
  # `ReadWriteLogRecord`, which does not exist before 1.39. The whole family
  # version-locks to itself (`opentelemetry-api==1.45.0` and friends), so it
  # moves as one set.

  otelVersion = "1.45.0";

  opentelemetry-api = wheelPackage {
    pname = "opentelemetry-api";
    wheelName = "opentelemetry_api";
    version = otelVersion;
    hash = "sha256-gOBoq6fNVsi1hRLWo2+NJcsd+qDApMwck4zPnzYtnLM=";
    dependencies = [ py.typing-extensions ];
    pythonImportsCheck = [ "opentelemetry.trace" ];
  };

  opentelemetry-semantic-conventions = wheelPackage {
    pname = "opentelemetry-semantic-conventions";
    wheelName = "opentelemetry_semantic_conventions";
    version = "0.66b0"; # the 1.45.0 generation
    hash = "sha256-F1sZ3ZjERz9PQ6Kx31kYb9e0pIzT93y+A0OLbW/aIwo=";
    dependencies = [ opentelemetry-api py.typing-extensions ];
    pythonImportsCheck = [ "opentelemetry.semconv" ];
  };

  opentelemetry-sdk = wheelPackage {
    pname = "opentelemetry-sdk";
    wheelName = "opentelemetry_sdk";
    version = otelVersion;
    hash = "sha256-XcY0yUZUb2G3V8WxeB+f0aEOlv+vc1fHl+UI/pxX514=";
    dependencies = [
      opentelemetry-api
      opentelemetry-semantic-conventions
      py.typing-extensions
    ];
    pythonImportsCheck = [ "opentelemetry.sdk.trace" ];
  };

  opentelemetry-proto = wheelPackage {
    pname = "opentelemetry-proto";
    wheelName = "opentelemetry_proto";
    version = otelVersion;
    hash = "sha256-lzFWY1nXuOHuHhSdjkrWhlurll5letM4fsJ4TRaSdmY=";
    dependencies = [ py.protobuf ];
    pythonImportsCheck = [ "opentelemetry.proto" ];
  };

  opentelemetry-exporter-otlp-proto-common = wheelPackage {
    pname = "opentelemetry-exporter-otlp-proto-common";
    wheelName = "opentelemetry_exporter_otlp_proto_common";
    version = otelVersion;
    hash = "sha256-fhQQrm0+0wH3p0vslkZ9UZ0/N+UvnZWzCa4SXloa+GM=";
    dependencies = [ opentelemetry-proto ];
    pythonImportsCheck = [ "opentelemetry.exporter.otlp.proto.common" ];
  };

  opentelemetry-exporter-http-transport = wheelPackage {
    pname = "opentelemetry-exporter-http-transport";
    wheelName = "opentelemetry_exporter_http_transport";
    version = "0.66b0";
    hash = "sha256-yCaJkooRUFoqCiagSv4M4G0nDT25hLwWwagP+pAtsA4=";
    dependencies = [ opentelemetry-api py.urllib3 ];
  };

  opentelemetry-exporter-otlp-common = wheelPackage {
    pname = "opentelemetry-exporter-otlp-common";
    wheelName = "opentelemetry_exporter_otlp_common";
    version = "0.66b0";
    hash = "sha256-NdJMhnMQ9HE6lziwICtrred5VUGPzLni9+6gG3YmORY=";
    dependencies = [ opentelemetry-sdk ];
  };

  opentelemetry-exporter-otlp-proto-grpc = wheelPackage {
    pname = "opentelemetry-exporter-otlp-proto-grpc";
    wheelName = "opentelemetry_exporter_otlp_proto_grpc";
    version = otelVersion;
    hash = "sha256-WoRgRkpCH94kW+DrHK1sYFmgeEXRiWr7dMlj+EcXkHA=";
    dependencies = [
      opentelemetry-api
      opentelemetry-exporter-otlp-common
      opentelemetry-exporter-otlp-proto-common
      opentelemetry-proto
      opentelemetry-sdk
      py.googleapis-common-protos
      py.grpcio
      py.typing-extensions
    ];
    pythonImportsCheck = [ "opentelemetry.exporter.otlp.proto.grpc" ];
  };

  opentelemetry-exporter-otlp-proto-http = wheelPackage {
    pname = "opentelemetry-exporter-otlp-proto-http";
    wheelName = "opentelemetry_exporter_otlp_proto_http";
    version = otelVersion;
    hash = "sha256-dDhfmSZtr97/9B89pLdvbbp50jep1Eh+b/HuZTx0oKM=";
    dependencies = [
      opentelemetry-api
      opentelemetry-exporter-otlp-common
      opentelemetry-exporter-otlp-proto-common
      opentelemetry-proto
      opentelemetry-sdk
      py.googleapis-common-protos
      opentelemetry-exporter-http-transport
      py.typing-extensions
    ];
    pythonImportsCheck = [ "opentelemetry.exporter.otlp.proto.http" ];
  };

  # Metadata-only package pulling in both transports; livekit-agents depends on
  # it by name even though it only imports the http one.
  opentelemetry-exporter-otlp = wheelPackage {
    pname = "opentelemetry-exporter-otlp";
    wheelName = "opentelemetry_exporter_otlp";
    version = otelVersion;
    hash = "sha256-PemlsYZI3BJMdR9UfYx6k7F33a5VJWaYGnktGKBjFFw=";
    dependencies = [
      opentelemetry-exporter-otlp-proto-grpc
      opentelemetry-exporter-otlp-proto-http
    ];
  };

  # --- LiveKit -------------------------------------------------------------

  livekit-protocol = wheelPackage {
    pname = "livekit-protocol";
    wheelName = "livekit_protocol";
    version = "2.0.1";
    hash = "sha256-ucLmR7eGO+dNgyAJPJkbbyNhBjjqgzkgVNKsGAS7qQM=";
    dependencies = [ py.protobuf py.types-protobuf ];
    pythonImportsCheck = [ "livekit.protocol" ];
  };

  livekit-api = wheelPackage {
    pname = "livekit-api";
    wheelName = "livekit_api";
    version = "2.0.1";
    hash = "sha256-+EPnJ/5yv2AF/+wlBvxGqapSR8FQkojzYYLne+35KcY=";
    dependencies = [
      livekit-protocol
      livekitPy.aiohttp
      py.idna
      multidict
      py.protobuf
      pyjwt
      py.types-protobuf
    ];
    pythonImportsCheck = [ "livekit.api" ];
  };

  # Agents 1.9.2 pins the RTC SDK to 1.2.1 exactly.
  # The rtc SDK. `livekit` is the PyPI name; the module is `livekit.rtc`, and
  # the 27MB liblivekit_ffi.so under its resources/ is the Rust core.
  livekit-rtc = wheelPackage (
    nativeWheel
    // {
      pname = "livekit";
      wheelName = "livekit";
      version = "1.2.1";
      platform = "manylinux_2_28_x86_64";
      hash = "sha256-yaAmnMI6iJ4g9xZAWln7rjdaAkjqPS0EPaEDz7C3FxE=";
      dependencies = [
        py.aiofiles
        py.numpy
        py.protobuf
        py.types-protobuf
      ];
      pythonImportsCheck = [ "livekit.rtc" ];
    }
  );

  # Sentence segmentation for the agent's text pipeline. C++ extension.
  livekit-blingfire = wheelPackage (
    nativeWheel
    // {
      pname = "livekit-blingfire";
      wheelName = "livekit_blingfire";
      version = "1.2.1";
      python = "cp314";
      abi = "cp314";
      platform = "manylinux_2_24_x86_64.manylinux_2_28_x86_64";
      hash = "sha256-R5WqBalzf7po4eZVNB3po7r187kWvb3HOK113NlM9YY=";
      pythonImportsCheck = [ "livekit.blingfire" ];
    }
  );

  # The v1-mini detector loads the bundled model without network access.
  livekit-local-inference = wheelPackage (
    nativeWheel
    // {
      pname = "livekit-local-inference";
      wheelName = "livekit_local_inference";
      version = "0.3.2";
      python = "cp314";
      abi = "cp314";
      platform = "manylinux_2_27_x86_64.manylinux_2_28_x86_64";
      hash = "sha256-MIKDUbMAUIuj2jqDUkZEJmMF+sxD1HfsnQ3F5VJ4tWA=";
      pythonImportsCheck = [ "livekit.local_inference" ];
    }
  );

  # nixpkgs has 0.55.2; livekit-agents pins json-repair exactly.
  json-repair = wheelPackage {
    pname = "json-repair";
    wheelName = "json_repair";
    version = "0.63.5";
    hash = "sha256-DjmzBm94KbS9f8YU5GPP1P96TEb4L1tlQx/BHimnTIE=";
    pythonImportsCheck = [ "json_repair" ];
  };

  # OpenAI's realtime extra requires websockets <16; nixpkgs is already on 16,
  # so pin the newest compatible pure wheel instead of inheriting that version.
  websockets = wheelPackage {
    pname = "websockets";
    wheelName = "websockets";
    version = "15.0.1";
    hash = "sha256-96hm+8Hpe1xhfuQRbaqgm3IhAdSjwXDHh0ULpAn5c28=";
    pythonImportsCheck = [ "websockets" ];
  };

  # Agents imports the OpenAI client, including its realtime extra.
  openai = wheelPackage {
    pname = "openai";
    wheelName = "openai";
    version = "3.19.0";
    hash = "sha256-6qWVhTMuVKv3HIAR2b/bO0rs6tc6Cq2XfpeXVnVtQt8=";
    dependencies = [
      py.anyio
      httpx2
      jiter
      py.pydantic
      py.sniffio
      py.typing-extensions
      websockets
    ];
    pythonImportsCheck = [ "openai" ];
  };

  livekit-agents = wheelPackage {
    pname = "livekit-agents";
    wheelName = "livekit_agents";
    version = "1.9.2";
    hash = "sha256-jT1bxs/SlCf95OPPszASIgDfSRb/PuVe7r1qoBq1G3A=";

    # nixpkgs builds upstream's nest-asyncio v1.6.0 tag, but that tag's own
    # metadata still reports 1.5.9 (upstream forgot the bump). The bound is
    # satisfied by the code; only the version string it self-reports is stale.
    pythonRelaxDeps = [ "nest-asyncio" ];

    dependencies = [
      httpx2
      json-repair
      livekit-api
      livekit-blingfire
      livekit-local-inference
      livekit-protocol
      livekit-rtc
      opentelemetry-api
      opentelemetry-exporter-otlp
      opentelemetry-sdk
      py.aiofiles
      livekitPy.aiohttp
      py.av
      py.certifi
      py.click
      py.colorama
      py.docstring-parser
      py.eval-type-backport
      py.nest-asyncio
      py.numpy
      py.pillow
      openai
      py.prometheus-client
      py.protobuf
      py.psutil
      py.pydantic
      pyjwt
      py.pyyaml
      py.sounddevice
      py.typer
      py.types-protobuf
      py.typing-extensions
      py.watchfiles
    ];

    pythonImportsCheck = [ "livekit.agents" ];
  };

  # Ships resources/silero_vad.onnx (2.3MB) inside the wheel, so VAD needs no
  # network at import or at first use.
  livekit-plugins-silero = wheelPackage {
    pname = "livekit-plugins-silero";
    wheelName = "livekit_plugins_silero";
    version = "1.9.2";
    hash = "sha256-H274X0eXNskEMjqdO6jWXwFYqE0S4pPGb/m6QnyKxLQ=";
    dependencies = [
      livekit-agents
      py.numpy
      py.onnxruntime
    ];
    pythonImportsCheck = [ "livekit.plugins.silero" ];
  };

  # The ElevenLabs plugin is pure Python and shares the pinned agent runtime.
  # Its upstream wheel is py3-none-any, so it is compatible with this cp314 env.
  livekit-plugins-elevenlabs = wheelPackage {
    pname = "livekit-plugins-elevenlabs";
    wheelName = "livekit_plugins_elevenlabs";
    version = "1.9.2";
    hash = "sha256-UJDO4Py1NsLIOqFtni3jTSWs3tkzoGAlG3u0jWqSP5U=";
    dependencies = [ livekit-agents ];
    pythonImportsCheck = [ "livekit.plugins.elevenlabs" ];
  };

in
assert pythonVersionOk;

# livekit-agents ships no console scripts — agents are run as
# `python <agent>.py start`, so `bin/python` is the entry point that matters.
(pkgs.python3.withPackages (_: [
  livekit-agents
  livekit-plugins-silero
  livekit-plugins-elevenlabs
])).overrideAttrs
  (old: {
    # Exercise the bundled turn detector and VAD with no network or user cache.
    postBuild = (old.postBuild or "") + ''
      mkdir -p "$TMPDIR/clean-home" "$TMPDIR/clean-cache"
      env -i HOME="$TMPDIR/clean-home" XDG_CACHE_HOME="$TMPDIR/clean-cache" PATH="${pkgs.coreutils}/bin" "$out/bin/python" - <<'PY'
      from importlib.resources import files
      from pathlib import Path
      import numpy as np
      import livekit.agents
      from livekit.agents.inference import TurnDetector
      from livekit.local_inference import EOT, EOT_THRESHOLDS
      from livekit.plugins import elevenlabs, silero

      assert livekit.agents.__version__ == "1.9.2"
      assert TurnDetector(version="v1-mini").model == "turn-detector-v1-mini"
      assert {"en", "es"} <= EOT_THRESHOLDS.keys()
      score = EOT().predict(np.zeros(16000, dtype=np.int16), turn_samples=16000)
      assert 0 <= score <= 1, score
      stt = elevenlabs.STT(model="scribe_v3_live", api_key="synthetic-test-key")
      assert stt.capabilities.streaming and stt.capabilities.interim_results

      # The key is synthetic; constructing the plugin must not make a request.
      elevenlabs.TTS(api_key="synthetic-test-key")

      onnx = Path(str(files("livekit.plugins.silero.resources") / "silero_vad.onnx")).resolve()
      assert onnx.is_file(), f"silero_vad.onnx missing: {onnx}"
      assert str(onnx).startswith("/nix/store/"), f"silero_vad.onnx outside the store: {onnx}"

      silero.VAD.load()
      PY
    '';
  })
