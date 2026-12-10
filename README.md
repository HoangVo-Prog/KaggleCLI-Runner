# KaggleCLI-Runner

`kgr` submits Python scripts and notebooks to Kaggle and tracks their exact versions in a local Windows ledger. It runs in the foreground. Closing the CLI does not cancel an accepted workload. No assistant, project configuration file, scheduler or background process is required.

**Every submission requests `is_private = false` and `enable_internet = true`.** There is no private or offline submission mode. Only submit source and outputs you are authorized to publish. Public code can disclose attached data, environment details and logs. Runner does not scan your program for secrets.

## Install and configure

Use Python 3.11 or later on Windows. From a checkout, install into your chosen environment with `python -m pip install .`. Both `kgr --help` and `python -m kaggle_runner --help` describe the same interface. Configure one account once:

```powershell
kgr configure --owner example
kgr slots --cached
kgr auth check
```

Before `auth check` or other online commands, supply `KAGGLE_API_TOKEN` to the process using your normal secret-management method. Do not pass a token on the command line. The token principal must match the configured username. Runner does not load `.env`, `kaggle.json` or alternative identities. A token replacement for the same principal does not create a new ledger.

## Submit and inspect

```powershell
kgr validate train.py --compute cpu
kgr submit train.py --compute cpu --key baseline-01 --json
kgr submit infer.ipynb --compute gpu --dataset example/images --dataset example/labels --model example/encoder/pytorch/base/3 --model example/head/pytorch/base/1
kgr status --key baseline-01 --cached --json
kgr list --limit 20
kgr report --compute gpu --limit 5
```

Validation parses but never executes the source locally. Only the source snapshot and generated metadata are staged; neighboring files are not uploaded. Dataset references are floating, model references include a version. The original SHA-256 identifies the input; the SDK request can normalize notebook cell sources and clear outputs. A repeated caller key with the same intent returns its existing outcome without another send. Unkeyed confirmed submissions are independent intents.

Independent shells or scripts can call `submit` concurrently against **the same local installation**. SQLite reserves a CPU or GPU hold transactionally. Default limits are five CPU and two GPU; the total of seven is informational. T4×2 consumes one GPU hold. A queued or uncertain submission holds capacity but proves neither running hardware nor free provider capacity. A terminal `COMPLETE` or `ERROR` for the exact version releases the hold. Ordinary submission does not scan account history or require a quota lookup. `kgr slots --quota` records a GPU quota observation; while Kaggle reports GPU quota exhausted, GPU submissions are refused locally and CPU submissions continue (see [GPU quota](docs/cli-reference.md#gpu-quota)).

```powershell
kgr status RUN_ID
kgr refresh RUN_ID
kgr logs RUN_ID --out .\run.log
kgr output RUN_ID --out .\new-results
kgr recover RUN_ID --json
```

Replace `RUN_ID` with the UUID returned by `submit`. Use new destinations for retrieved files. The ledger, immutable inputs and default artifacts live under `%LOCALAPPDATA%\KaggleCLI-Runner`; do not reset this directory to free a slot. A lost save response is not proof of refusal: inspect the original run rather than sending a replacement. `report --cached` and `list` work without credentials. The CLI has no remote cancellation or deletion command.

For offline verification in the canonical Windows development environment, run `& 'D:\Miniconda\envs\python_311\python.exe' tools\offline_tests.py`. It tests a disposable checkout with fake providers and network denied, including Python subprocesses.

See the [CLI reference](docs/cli-reference.md) for exits, report semantics and operator recovery; the [maintainer checklist](docs/maintainer-checklist.md) for offline testing and quiescent backup; and the [historical provider observations](docs/kaggle-behavior.md) for queue, capacity and version limitations. Seven overlapping local requests do not prove seven concurrent remote executions.
