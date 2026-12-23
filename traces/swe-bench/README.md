# swe-bench 轨迹（自包含）

仓库自带的 SWE-bench 回放轨迹池（`replays/` 下 55 条，与外部
`agent-workload-benchmark-suite` 的 `artifacts/swe-bench` 运行集一一对应），每条轨迹经
`manifest.json` 绑定 OCI 镜像、`memory`、`overlay_pool` 与历史 `swb-*` 模板名。`dataset.yaml` 声明
`replays/` 布局。

当前统一的轨迹回放基准 `tracebench`（`python3 -m tracebench`，默认 `--dataset swe-bench`；OSWorld 场景
用 `--dataset osworld` 读 `../osworld/`）直接读取这里的 `manifest.json` 与
`replays/*.replay.json`，按需构建自己的 `stb-<label>-<stem>-<hash>` 模板（默认 `--memory 4G`、
`--smp 1 --accel kvm --disk 20G`，ublk 用 `--lower ext4`，daxfs 用 `--lower erofs --backing-pmem
--overlay-pool <manifest>`），不依赖下表中的旧 `swb-*` 模板。下表保留轨迹与镜像/overlay-pool 索引供查阅
（`swb-*` 为早期模板命名，新测试不要求预先存在）。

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

## 并发回放与对比测试（tracebench）

统一入口为仓库根目录的 `python3 -m tracebench`（或 `make trace-bench ARGS="..."`）：普通用户直接运行，
内部通过 `sudo -n` 完成模板构建、`asdax serve` 与 root VMM 的 `/proc` 采样，自动构建/复用 `stb-*` 模板、
启停独立的 `asdax serve`、做纯宿主机内存/CPU 采样并输出 HTML + SVG + 2x PNG 报告到 `swe-runs/`（已 gitignore）。

```bash
# 默认 5 条不同类型的轨迹、daxfs vs ublk、每条 8 沙箱并发、4G RAM / 1 vCPU、跳过思考延迟
python3 -m tracebench

# 指定任意轨迹子集 / 保留 delay_time / 三模式对比
python3 -m tracebench aftership__clickhouse-sql-parser-128 alangpierce__sucrase-800 --backends daxfs,pmem,ublk
python3 -m tracebench --keep-delays --run-name with-delay
```

完整参数、内存/CPU 口径与报告说明见 [../../docs/trace-bench.md](../../docs/trace-bench.md)。
