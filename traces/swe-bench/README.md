# swe-bench 轨迹（自包含）

仓库自带的 SWE-bench 回放轨迹池（`replays/` 下 55 条，与外部
`agent-workload-benchmark-suite` 的 `artifacts/swe-bench` 运行集一一对应），每条轨迹经
`manifest.json` 绑定到一对模板（daxfs 主名 + `-ublk` 基线）及其 OCI 来源；模板的构建参数同时记录在各自
meta.json 的 `build` 字段里（`make rebuild-templates` 可从模板自身记录重放）。
`dataset.yaml` 声明 `replays/` 布局，使 suite runner 的 `--trajectory-dir traces/swe-bench`
只读取 `replays/*.replay.json`，不会把同层的 `manifest.json` 误当轨迹。

构建参数：`--memory 4G`（取 manifest）`--smp 2 --disk 20G --accel kvm`，ublk 用
`--lower ext4`，daxfs 用 `--lower erofs` 并另加 `--backing-pmem` 与 `--overlay-pool`
（逐条取 manifest，默认 4G）。下表模板名中的无后缀 `swb-*` 即当前 `--backing-pmem` 模板。

| 轨迹 | 步数 | 模板 | 镜像 | overlay 池 |
| --- | ---: | --- | --- | ---: |
| `aftership__clickhouse-sql-parser-128` | 119 | `swb-aftership-clickhouse-sql-parser-128[-ublk]` | `swerebench-x86-aftership-clickhouse-sql-parser:v1.0.0` | 4G |
| `alangpierce__sucrase-800` | 133 | `swb-alangpierce-sucrase-800[-ublk]` | `swerebench-x86-alangpierce-sucrase:v1.0.0` | 4G |
| `alecthomas__kong-169` | 102 | `swb-alecthomas-kong-169[-ublk]` | `swerebench-x86-alecthomas-kong:v1.0.0` | 4G |
| `apigee__registry-1142` | 102 | `swb-apigee-registry-1142[-ublk]` | `swerebench-x86-apigee-registry:v1.0.0` | 4G |
| `aquasecurity__tfsec-969` | 105 | `swb-aquasecurity-tfsec-969[-ublk]` | `swerebench-x86-aquasecurity-tfsec:969-8808315` | 4G |
| `auth0__auth0-spa-js-341` | 48 | `swb-auth0-auth0-spa-js-341[-ublk]` | `swerebench-x86-auth0-auth0-spa-js:341-6192758` | 4G |
| `bombsimon__wsl-108` | 85 | `swb-bombsimon-wsl-108[-ublk]` | `swerebench-x86-bombsimon-wsl:108-v1.0.0` | 4G |
| `bombsimon__wsl-173` | 93 | `swb-bombsimon-wsl-173[-ublk]` | `swerebench-x86-bombsimon-wsl:173-v1.0.0` | 4G |
| `caarlos0__env-223` | 94 | `swb-caarlos0-env-223[-ublk]` | `swerebench-x86-caarlos0-env:v1.0.0` | 4G |
| `capricorn86__happy-dom-824` | 47 | `swb-capricorn86-happy-dom-824[-ublk]` | `swerebench-x86-capricorn86-happy-dom:v1.0.0` | 4G |
| `ceph__go-ceph-889` | 34 | `swb-ceph-go-ceph-889[-ublk]` | `swerebench-x86-ceph-go-ceph:v1.0.0` | 4G |
| `cerbos__cerbos-1655` | 105 | `swb-cerbos-cerbos-1655[-ublk]` | `swerebench-x86-cerbos-cerbos:1655-a7d5e37` | 4G |
| `cometbft__cometbft-3045` | 122 | `swb-cometbft-cometbft-3045[-ublk]` | `swerebench-x86-cometbft-cometbft:v1.0.0` | 4G |
| `containrrr__watchtower-1784` | 74 | `swb-containrrr-watchtower-1784[-ublk]` | `swerebench-x86-containrrr-watchtower:1784-9180e95` | 4G |
| `datreeio__datree-401` | 58 | `swb-datreeio-datree-401[-ublk]` | `swerebench-x86-datreeio-datree:401-799d634` | 4G |
| `editorconfig-checker__editorconfig-checker-126` | 96 | `swb-editorconfig-checker-editorconfig-checker-126[-ublk]` | `swerebench-x86-editorconfig-checker-editorconfig-checker:v1.0.0` | 4G |
| `fabien0102__ts-to-zod-240` | 101 | `swb-fabien0102-ts-to-zod-240[-ublk]` | `swerebench-x86-fabien0102-ts-to-zod:240-16b5ce6` | 4G |
| `fhir__sushi-439` | 95 | `swb-fhir-sushi-439[-ublk]` | `swerebench-x86-fhir-sushi:439-3cf43a3` | 4G |
| `fhir__sushi-513` | 110 | `swb-fhir-sushi-513[-ublk]` | `swerebench-x86-fhir-sushi:513-709158e` | 4G |
| `formidablelabs__urql-410` | 50 | `swb-formidablelabs-urql-410[-ublk]` | `swerebench-x86-formidablelabs-urql:410-f7e207b` | 4G |
| `gavv__httpexpect-230` | 98 | `swb-gavv-httpexpect-230[-ublk]` | `swerebench-x86-gavv-httpexpect:v1.0.0` | 4G |
| `goadesign__goa-3127` | 113 | `swb-goadesign-goa-3127[-ublk]` | `swerebench-x86-goadesign-goa:v1.0.0` | 4G |
| `goadesign__goa-3497` | 95 | `swb-goadesign-goa-3497[-ublk]` | `swerebench-x86-goadesign-goa:3497-e41215d` | 4G |
| `googleapis__java-storage-2661` | 95 | `swb-googleapis-java-storage-2661[-ublk]` | `swerebench-x86-googleapis-java-storage:v1.0.0` | 4G |
| `hetznercloud__hcloud-go-45` | 52 | `swb-hetznercloud-hcloud-go-45[-ublk]` | `swerebench-x86-hetznercloud-hcloud-go:45-482fc40` | 4G |
| `hipparchus-math__hipparchus-266` | 54 | `swb-hipparchus-math-hipparchus-266[-ublk]` | `swerebench-x86-hipparchus-math-hipparchus:v1.0.0` | 4G |
| `jhipster__generator-jhipster-9405` | 116 | `swb-jhipster-generator-jhipster-9405[-ublk]` | `swerebench-x86-jhipster-generator-jhipster:9405-637aafb` | 4G |
| `ktsn__vuex-smart-module-243` | 78 | `swb-ktsn-vuex-smart-module-243[-ublk]` | `swerebench-x86-ktsn-vuex-smart-module:243-4edbc13` | 4G |
| `kubernetes-sigs__cloud-provider-azure-892` | 99 | `swb-kubernetes-sigs-cloud-provider-azure-892[-ublk]` | `swerebench-x86-kubernetes-sigs-cloud-provider-azure:v1.0.0` | 4G |
| `kubernetes-sigs__kwok-144` | 118 | `swb-kubernetes-sigs-kwok-144[-ublk]` | `swerebench-x86-kubernetes-sigs-kwok:144-8c0fd3e` | 4G |
| `lingui__js-lingui-807` | 102 | `swb-lingui-js-lingui-807[-ublk]` | `swerebench-x86-lingui-js-lingui:v1.0.0` | 4G |
| `microsoft__mssql-jdbc-1838` | 57 | `swb-microsoft-mssql-jdbc-1838[-ublk]` | `swerebench-x86-microsoft-mssql-jdbc:v1.0.0` | 4G |
| `mmcdole__gofeed-259` | 73 | `swb-mmcdole-gofeed-259[-ublk]` | `swerebench-x86-mmcdole-gofeed:v1.0.0` | 4G |
| `moov-io__customers-275` | 47 | `swb-moov-io-customers-275[-ublk]` | `swerebench-x86-moov-io-customers:v1.0.0` | 4G |
| `nats-io__nats-server-4298` | 95 | `swb-nats-io-nats-server-4298[-ublk]` | `swerebench-x86-nats-io-nats-server:4298-37d3220` | 4G |
| `nats-io__nats-server-5783` | 108 | `swb-nats-io-nats-server-5783[-ublk]` | `swerebench-x86-nats-io-nats-server:v1.0.0` | 4G |
| `ontodev__robot-1225` | 49 | `swb-ontodev-robot-1225[-ublk]` | `swerebench-x86-ontodev-robot:v1.0.0` | 4G |
| `openrefine__openrefine-6161` | 50 | `swb-openrefine-openrefine-6161[-ublk]` | `swerebench-x86-openrefine-openrefine:v1.0.0` | 4G |
| `openrefine__openrefine-7176` | 34 | `swb-openrefine-openrefine-7176[-ublk]` | `swerebench-x86-openrefine-openrefine:7176-d92d8e5` | 4G |
| `opossum-tool__opossumui-2503` | 60 | `swb-opossum-tool-opossumui-2503[-ublk]` | `swerebench-x86-opossum-tool-opossumui:2503-0da6d46` | 4G |
| `ota-meshi__eslint-plugin-regexp-285` | 83 | `swb-ota-meshi-eslint-plugin-regexp-285[-ublk]` | `swerebench-x86-ota-meshi-eslint-plugin-regexp:285-0eced9d` | 4G |
| `ota-meshi__eslint-plugin-svelte-302` | 110 | `swb-ota-meshi-eslint-plugin-svelte-302[-ublk]` | `swerebench-x86-ota-meshi-eslint-plugin-svelte:v1.0.0` | 4G |
| `plexsystems__konstraint-275` | 100 | `swb-plexsystems-konstraint-275[-ublk]` | `swerebench-x86-plexsystems-konstraint:275-2113156` | 4G |
| `primefaces__primefaces-8980` | 56 | `swb-primefaces-primefaces-8980[-ublk]` | `swerebench-x86-primefaces-primefaces:v1.0.0` | 4G |
| `promptfoo__promptfoo-88` | 111 | `swb-promptfoo-promptfoo-88[-ublk]` | `swerebench-x86-promptfoo-promptfoo:88-8de6e12` | 4G |
| `rancher-sandbox__cluster-api-provider-rke2-115` | 118 | `swb-rancher-sandbox-cluster-api-provider-rke2-115[-ublk]` | `swerebench-x86-rancher-sandbox-cluster-api-provider-rke2:115-e9f3693` | 4G |
| `rs__zerolog-663` | 99 | `swb-rs-zerolog-663[-ublk]` | `swerebench-x86-rs-zerolog:v1.0.0` | 4G |
| `spoonlabs__gumtree-spoon-ast-diff-182` | 97 | `swb-spoonlabs-gumtree-spoon-ast-diff-182[-ublk]` | `swerebench-x86-spoonlabs-gumtree-spoon-ast-diff:v1.0.0` | 4G |
| `tikv__pd-5480` | 109 | `swb-tikv-pd-5480[-ublk]` | `swerebench-x86-tikv-pd:5480-d269010` | 4G |
| `triggermesh__aws-event-sources-152` | 32 | `swb-triggermesh-aws-event-sources-152[-ublk]` | `swerebench-x86-triggermesh-aws-event-sources:152-12fb626` | 4G |
| `typescript-eslint__tslint-to-eslint-config-712` | 95 | `swb-typescript-eslint-tslint-to-eslint-config-712[-ublk]` | `swerebench-x86-typescript-eslint-tslint-to-eslint-config:v1.0.0` | 4G |
| `vaskoz__dailycodingproblem-go-562` | 45 | `swb-vaskoz-dailycodingproblem-go-562[-ublk]` | `swerebench-x86-vaskoz-dailycodingproblem-go:562-ae3c2bd` | 4G |
| `vaskoz__dailycodingproblem-go-653` | 43 | `swb-vaskoz-dailycodingproblem-go-653[-ublk]` | `swerebench-x86-vaskoz-dailycodingproblem-go:653-6dd851b` | 4G |
| `vaskoz__dailycodingproblem-go-763` | 33 | `swb-vaskoz-dailycodingproblem-go-763[-ublk]` | `swerebench-x86-vaskoz-dailycodingproblem-go:763-75b96f3` | 2G |
| `wikidata__wikidata-toolkit-717` | 101 | `swb-wikidata-wikidata-toolkit-717[-ublk]` | `swerebench-x86-wikidata-wikidata-toolkit:v1.0.0` | 4G |

## 单轨迹 A/B 对拍（正确性）

```bash
sudo -E uv run --with e2b==2.46.0 python3 dev/replay.py \
    --trajectory vaskoz__dailycodingproblem-go-763
```

一次回放 = 同一轨迹在 ublk（基线）与 daxfs 两个模板上各跑一遍，
逐步对拍 rc/stdout/stderr（`compare.csv`），结果与 serve 日志落在
`build/replay/runs/<轨迹>-<时间戳>/`。`--modes ublk` 可只跑基线，
`--image/--name/--overlay-pool/--memory` 可覆盖 manifest 值。
镜像源与拉取凭据沿用 docker 配置；模板缺失时自动按 manifest 里的
镜像构建。

## 高并发性能测试（吞吐 / 超分）

`dev/replay.py` 是单轨迹逐步对拍工具；多沙箱高并发与 A/B 内存/吞吐对比优先用统一 harness
（自动建/复用模板、写子集 image map、采样 guest vsock `/proc` 与 QEMU PSS/fincore、出对比报告）：

```bash
sudo -E python3 dev/replay-bench.py --dataset swe-bench "$S" \
  --stage ab --ab-modes ublk,daxfs --only vaskoz__dailycodingproblem-go-763 \
  --base-count 2 --ratios 1,2 --repeats 1 --duration 5m -o build/swe-bench/runs/demo-ab
```

手工调 suite runner 时 per-mode image map 可用 `python3 dev/swb-image-maps.py` 生成到
`build/replay/image-maps/`（模板批量构建薄壳 `dev/swb-templates.py`）。完整协议与手工 runbook 见
`docs/replay-bench.md` 与 `docs/swebench-replay.md`。
