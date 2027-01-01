<!-- markdownlint-disable MD013 -->
<!-- markdownlint-disable MD024 -->

# Changelog

## [0.9.5](https://github.com/reanahub/reana-workflow-controller/compare/0.9.4...0.9.5) (2027-01-01)


### ⚠ BREAKING CHANGES

* **manager:** Use per-session notebook tokens instead of REANA access tokens and deploy the matching OIDC server and client with the updated database schema. Use notebook images that honour NOTEBOOK_ARGS and rename user secrets that collide with reserved session variables. Workflow-engine containers no longer receive automatically mounted Kubernetes service account credentials.

### Build

* **docker:** set UTF-8 locale explicitly ([#737](https://github.com/reanahub/reana-workflow-controller/issues/737)) ([21139b2](https://github.com/reanahub/reana-workflow-controller/commit/21139b23326845c2793fbdd09e38b27e7a5c8470))
* **python:** declare licence without deprecated classifier ([#733](https://github.com/reanahub/reana-workflow-controller/issues/733)) ([f3ef067](https://github.com/reanahub/reana-workflow-controller/commit/f3ef06783f0fdb92701458dcdc2583173890a020))
* **python:** fix "package would be ignored" warnings ([#736](https://github.com/reanahub/reana-workflow-controller/issues/736)) ([b90b44a](https://github.com/reanahub/reana-workflow-controller/commit/b90b44a12fac39f891edc754781645e503452809))
* **python:** pin setuptools below 81 ([#670](https://github.com/reanahub/reana-workflow-controller/issues/670)) ([6e50d00](https://github.com/reanahub/reana-workflow-controller/commit/6e50d0075d83665005d0ec6b4dc944314a434046))
* **python:** require Python 3.12 or later ([#756](https://github.com/reanahub/reana-workflow-controller/issues/756)) ([7f5b364](https://github.com/reanahub/reana-workflow-controller/commit/7f5b364e951cba8ff26dc4aa467271bdcc3a4a71))
* **python:** upgrade to Flask 3.x ([#678](https://github.com/reanahub/reana-workflow-controller/issues/678)) ([332aa83](https://github.com/reanahub/reana-workflow-controller/commit/332aa839f61bd145b4a16cdb28c615aa3673e554))
* **python:** use pyuwsgi for pre-built wheels ([#669](https://github.com/reanahub/reana-workflow-controller/issues/669)) ([46200f6](https://github.com/reanahub/reana-workflow-controller/commit/46200f6ab5338060dcd6931b5a77cd61f0d5fb60))


### Features

* **config:** propagate minimum Kubernetes job user ID env var ([#684](https://github.com/reanahub/reana-workflow-controller/issues/684)) ([9bfa405](https://github.com/reanahub/reana-workflow-controller/commit/9bfa405df1db33781d9fd9fc16e5e6590331a3a1))
* **dask:** add nthreads option to `dask-worker` command ([#636](https://github.com/reanahub/reana-workflow-controller/issues/636)) ([eaf2b59](https://github.com/reanahub/reana-workflow-controller/commit/eaf2b592679c8be5bb25b0ccb1ef9d71a6f432f9))
* **dask:** create Kerberos sidecars for Dask workflows ([#632](https://github.com/reanahub/reana-workflow-controller/issues/632)) ([0f90c8a](https://github.com/reanahub/reana-workflow-controller/commit/0f90c8aedd79d14528256826893591ca874d0492))
* **dask:** create Rucio sidecars for Dask workflows ([#634](https://github.com/reanahub/reana-workflow-controller/issues/634)) ([89c390e](https://github.com/reanahub/reana-workflow-controller/commit/89c390ea15ef37ea7522ddd8ce6357bc8620a8b8))
* **dask:** create VOMS proxy sidecars for Dask workflows ([#633](https://github.com/reanahub/reana-workflow-controller/issues/633)) ([24cb362](https://github.com/reanahub/reana-workflow-controller/commit/24cb362f0a7e6d49b4af6689c49590cd2cde2ad0))
* **dask:** introduce labels and node selector to Dask resources ([#628](https://github.com/reanahub/reana-workflow-controller/issues/628)) ([3a8e37e](https://github.com/reanahub/reana-workflow-controller/commit/3a8e37e46037f312b0f629a146f13f0f1667d041)), refs [#623](https://github.com/reanahub/reana-workflow-controller/issues/623)
* **dask:** return service logs and fix service status handling ([#651](https://github.com/reanahub/reana-workflow-controller/issues/651)) ([ee87fd7](https://github.com/reanahub/reana-workflow-controller/commit/ee87fd73a863e17869ba3fabadacabb0af82788b)), refs [#627](https://github.com/reanahub/reana-workflow-controller/issues/627)
* **docker:** externalise uWSGI controller configuration ([#683](https://github.com/reanahub/reana-workflow-controller/issues/683)) ([2835455](https://github.com/reanahub/reana-workflow-controller/commit/28354556f481ac20c33f69c9829a67ac2293e812))
* **k8s:** support custom namespaces for Dask resources ([#621](https://github.com/reanahub/reana-workflow-controller/issues/621)) ([fbab460](https://github.com/reanahub/reana-workflow-controller/commit/fbab4600076bc5d89745eaa75bfeae8ed33ab976))
* **list:** display interactive sessions ([#662](https://github.com/reanahub/reana-workflow-controller/issues/662)) ([eebd278](https://github.com/reanahub/reana-workflow-controller/commit/eebd2784608feb6adeaaee3ee6ef0099c5ad4b25))
* **manager:** add `user-uuid` label to runtime batch pods ([#665](https://github.com/reanahub/reana-workflow-controller/issues/665)) ([f8c4f79](https://github.com/reanahub/reana-workflow-controller/commit/f8c4f798f7566d4d9e38a119949839ba280ec5d8)), refs [#664](https://github.com/reanahub/reana-workflow-controller/issues/664)
* **manager:** add Kueue scheduling option for user workloads ([#658](https://github.com/reanahub/reana-workflow-controller/issues/658)) ([5ca4f44](https://github.com/reanahub/reana-workflow-controller/commit/5ca4f4408ab3c2031484dd6d38e165fb84343e33))
* **manager:** add read-only root filesystem option for user pods ([#707](https://github.com/reanahub/reana-workflow-controller/issues/707)) ([f9a904f](https://github.com/reanahub/reana-workflow-controller/commit/f9a904f5241debab1bc1ee3b4ac84f26a93ee02d))
* **manager:** harden workflow run and session pods ([#694](https://github.com/reanahub/reana-workflow-controller/issues/694)) ([ae7f5f9](https://github.com/reanahub/reana-workflow-controller/commit/ae7f5f908700749178d1ea67c12ccb855f5d8e77))
* **manager:** isolate notebook and service account tokens ([#696](https://github.com/reanahub/reana-workflow-controller/issues/696)) ([07416c4](https://github.com/reanahub/reana-workflow-controller/commit/07416c4971853d4f87798550c9e07f102bc96826))
* **manager:** label runtime objects with reana.io labels ([#755](https://github.com/reanahub/reana-workflow-controller/issues/755)) ([77201d7](https://github.com/reanahub/reana-workflow-controller/commit/77201d7e2d12f40966163196f47e84d40e604ed4)), refs [#667](https://github.com/reanahub/reana-workflow-controller/issues/667) [#503](https://github.com/reanahub/reana-workflow-controller/issues/503)
* **manager:** pass K8s requests/limits to job controller ([#643](https://github.com/reanahub/reana-workflow-controller/issues/643)) ([c8a6540](https://github.com/reanahub/reana-workflow-controller/commit/c8a6540bb2b2d9b4502d3350ff5dfe570ab38487))
* **manager:** pass K8s requests/limits to job controller ([#643](https://github.com/reanahub/reana-workflow-controller/issues/643)) ([71aa633](https://github.com/reanahub/reana-workflow-controller/commit/71aa633d83b97aa9f3a230b4845e3d27323d1bbf))
* **manager:** set runAsNonRoot on workflow-engine container ([#685](https://github.com/reanahub/reana-workflow-controller/issues/685)) ([11b19db](https://github.com/reanahub/reana-workflow-controller/commit/11b19dbc4a968aba56811bea2b041126f84691f0))
* **opensearch:** capture logs from Dask cluster pods ([#616](https://github.com/reanahub/reana-workflow-controller/issues/616)) ([51fad95](https://github.com/reanahub/reana-workflow-controller/commit/51fad95d5c7d08712e5e9b1b3f0ae055704891b2)), refs [#610](https://github.com/reanahub/reana-workflow-controller/issues/610)
* **rest:** add services field to workflow endpoints ([#612](https://github.com/reanahub/reana-workflow-controller/issues/612)) ([afd1400](https://github.com/reanahub/reana-workflow-controller/commit/afd1400ddf79f972000830d8034e6d959afb00b3))
* **rest:** limit workspace file listing and add forced GC ([#657](https://github.com/reanahub/reana-workflow-controller/issues/657)) ([dc8bb22](https://github.com/reanahub/reana-workflow-controller/commit/dc8bb2220e91f85ff4bebe7bc1fc30863f56c7ce)), refs [#644](https://github.com/reanahub/reana-workflow-controller/issues/644)
* **validation:** sandbox workflow specification loading ([#693](https://github.com/reanahub/reana-workflow-controller/issues/693)) ([9ca3258](https://github.com/reanahub/reana-workflow-controller/commit/9ca3258e644cdfaddabef3f79cdad6324375456d))


### Bug fixes

* **config:** default OpenSearch user/password to empty ([#688](https://github.com/reanahub/reana-workflow-controller/issues/688)) ([f6343b6](https://github.com/reanahub/reana-workflow-controller/commit/f6343b68c178d03039c3c838af6207431c99b890))
* **config:** harmonise and align REANA host port handling ([#680](https://github.com/reanahub/reana-workflow-controller/issues/680)) ([5b6742d](https://github.com/reanahub/reana-workflow-controller/commit/5b6742deb4db1dca1c9f865396588de5bd9a6837))
* **config:** refuse running with an unset SECRET_KEY ([#688](https://github.com/reanahub/reana-workflow-controller/issues/688)) ([7b1fbd3](https://github.com/reanahub/reana-workflow-controller/commit/7b1fbd3c6385976745c88eefb63d412082652101))
* **config:** update reana-auth-vomsproxy to 1.3.1 to fix WLCG IAM ([#639](https://github.com/reanahub/reana-workflow-controller/issues/639)) ([12a9742](https://github.com/reanahub/reana-workflow-controller/commit/12a9742178db1ac7a0c3100a61ea23560471c2c7))
* **config:** use glob for egg-info in flake8 exclude ([#650](https://github.com/reanahub/reana-workflow-controller/issues/650)) ([8092761](https://github.com/reanahub/reana-workflow-controller/commit/809276132a101ac40b8bd26f105286155f9fc45f))
* **config:** validate runtime user and group names at startup ([#710](https://github.com/reanahub/reana-workflow-controller/issues/710)) ([f6ce541](https://github.com/reanahub/reana-workflow-controller/commit/f6ce541c5b3e3181e918eb0b5b2e180cabb41794))
* **consumer:** bypass kubernetes 36 pod log deserialiser ([#689](https://github.com/reanahub/reana-workflow-controller/issues/689)) ([895b55e](https://github.com/reanahub/reana-workflow-controller/commit/895b55e3b9abe813524e86ec026850ddc3298089))
* **consumer:** isolate workflow cleanup from GitLab failures ([#751](https://github.com/reanahub/reana-workflow-controller/issues/751)) ([6e4b3e7](https://github.com/reanahub/reana-workflow-controller/commit/6e4b3e7b27cb47fb5324cfa39b19c9ec47632593))
* **consumer:** keep status of stopped or deleted workflows ([#757](https://github.com/reanahub/reana-workflow-controller/issues/757)) ([44c8db8](https://github.com/reanahub/reana-workflow-controller/commit/44c8db8b6ec540bd803879e069db35435d220db3))
* **consumer:** log created status events by name ([#754](https://github.com/reanahub/reana-workflow-controller/issues/754)) ([7deafe8](https://github.com/reanahub/reana-workflow-controller/commit/7deafe8361765bdc0286e656b8c72deb1484458b))
* **consumer:** release database connection after ignored events ([#753](https://github.com/reanahub/reana-workflow-controller/issues/753)) ([0299307](https://github.com/reanahub/reana-workflow-controller/commit/02993077a9c037dd0b704fae5227b66d91b65149))
* **consumer:** store workflow engine logs with the final status ([#751](https://github.com/reanahub/reana-workflow-controller/issues/751)) ([aef7a0d](https://github.com/reanahub/reana-workflow-controller/commit/aef7a0d332afeed539f709e061ff0f2e5b65ac31))
* **dask:** catch cleanup errors on cluster creation failures ([#676](https://github.com/reanahub/reana-workflow-controller/issues/676)) ([abfaad7](https://github.com/reanahub/reana-workflow-controller/commit/abfaad7e63fa32cbb4f5297030e9b8539afe00c7))
* **dask:** check Traefik before creating dashboard ingress ([#629](https://github.com/reanahub/reana-workflow-controller/issues/629)) ([bb7b2ff](https://github.com/reanahub/reana-workflow-controller/commit/bb7b2ff2b23c169b2209c88bf1bc24aaa4021e9e))
* **dask:** create group-writable worker files ([#695](https://github.com/reanahub/reana-workflow-controller/issues/695)) ([0654955](https://github.com/reanahub/reana-workflow-controller/commit/065495532407579dc31eb1468c63d4b11d5324e7))
* **dask:** fix pulling from private container registries ([#677](https://github.com/reanahub/reana-workflow-controller/issues/677)) ([b6eafc5](https://github.com/reanahub/reana-workflow-controller/commit/b6eafc5177b7ca819118753318b4491f6f2ff6cd))
* **dask:** remove Dask clusters of workflows that fail to start ([#758](https://github.com/reanahub/reana-workflow-controller/issues/758)) ([c3ae74b](https://github.com/reanahub/reana-workflow-controller/commit/c3ae74bb337a26edad47a83b14a0d23fbdf495ab)), refs [#437](https://github.com/reanahub/reana-workflow-controller/issues/437) [#638](https://github.com/reanahub/reana-workflow-controller/issues/638)
* **dask:** respect runtime namespace when deleting Dask clusters ([#675](https://github.com/reanahub/reana-workflow-controller/issues/675)) ([fb48ea3](https://github.com/reanahub/reana-workflow-controller/commit/fb48ea3f1b2e5d74c9d533df4579da273c5d98fb))
* **dask:** restrict Dask cluster connections to their workflow ([#730](https://github.com/reanahub/reana-workflow-controller/issues/730)) ([6231ac2](https://github.com/reanahub/reana-workflow-controller/commit/6231ac2ca56c18791f32ea7831bf06282d7c8ca2))
* **dask:** start Dask pods without Kubernetes API access ([#727](https://github.com/reanahub/reana-workflow-controller/issues/727)) ([4076c6d](https://github.com/reanahub/reana-workflow-controller/commit/4076c6dd58cf54899935dd7b016714d3c66b8e4e))
* **dask:** use correct REANA host port for Dask service URLs ([#630](https://github.com/reanahub/reana-workflow-controller/issues/630)) ([a02767e](https://github.com/reanahub/reana-workflow-controller/commit/a02767ea9fe781c4f4a58c13f4420498bd760a0d))
* **docker:** use explicit uWSGI socket file ([#761](https://github.com/reanahub/reana-workflow-controller/issues/761)) ([b3396bb](https://github.com/reanahub/reana-workflow-controller/commit/b3396bb9cb23a9fcd702d12325c8fe4574d169f2))
* **factory:** initialise umask during app startup ([#695](https://github.com/reanahub/reana-workflow-controller/issues/695)) ([d1ec042](https://github.com/reanahub/reana-workflow-controller/commit/d1ec042f61bc3e64c8f9f1d5223cbb64ffb0a737))
* **git:** update .gitignore to exclude modules directory ([#687](https://github.com/reanahub/reana-workflow-controller/issues/687)) ([c797ed0](https://github.com/reanahub/reana-workflow-controller/commit/c797ed0a1f67b7b315ce5eba9a54612827509ff1))
* **k8s:** check readiness of Dask service pods ([#626](https://github.com/reanahub/reana-workflow-controller/issues/626)) ([2797300](https://github.com/reanahub/reana-workflow-controller/commit/279730051ecf3ad21d55f57c899cc574d40fe503)), refs [#625](https://github.com/reanahub/reana-workflow-controller/issues/625)
* **k8s:** improve error handling for Dask K8s resources ([#618](https://github.com/reanahub/reana-workflow-controller/issues/618)) ([a71ad83](https://github.com/reanahub/reana-workflow-controller/commit/a71ad83310c6dc880da6d33531a3ccc528c3d7a6)), refs [#617](https://github.com/reanahub/reana-workflow-controller/issues/617)
* **manager:** allow special characters in workflow file names ([#723](https://github.com/reanahub/reana-workflow-controller/issues/723)) ([8221bea](https://github.com/reanahub/reana-workflow-controller/commit/8221beafef72c30a44f4aa68db475368e6e86f97))
* **manager:** keep user secrets out of job controller env ([#708](https://github.com/reanahub/reana-workflow-controller/issues/708)) ([0a6eddb](https://github.com/reanahub/reana-workflow-controller/commit/0a6eddbf955a92c257c8caab9065c37f81b231e7))
* **manager:** pass workflow information to the job controller ([#728](https://github.com/reanahub/reana-workflow-controller/issues/728)) ([46ce508](https://github.com/reanahub/reana-workflow-controller/commit/46ce508e8dbe20cce5e6790377eec3acbba1844a))
* **manager:** publish workflow status through the job controller ([#731](https://github.com/reanahub/reana-workflow-controller/issues/731)) ([9d7b516](https://github.com/reanahub/reana-workflow-controller/commit/9d7b5162cc89bdf9a6f06a0699a951674e61fd62))
* **manager:** report an invalid CERN_USER secret in workflow logs ([#712](https://github.com/reanahub/reana-workflow-controller/issues/712)) ([0fd5f4f](https://github.com/reanahub/reana-workflow-controller/commit/0fd5f4f67465661562c4559b584646147a7a52fc))
* **manager:** report failed job cancellations on workflow stop ([#725](https://github.com/reanahub/reana-workflow-controller/issues/725)) ([cfbb420](https://github.com/reanahub/reana-workflow-controller/commit/cfbb420797fdda2de5e5629baf2b830d3d460350))
* **python:** replace deprecated V1Handler with V1LifecycleHandler ([#672](https://github.com/reanahub/reana-workflow-controller/issues/672)) ([942a313](https://github.com/reanahub/reana-workflow-controller/commit/942a313440dbe198b70bbbf75951d7afa620da0e))
* **rest:** compare symbolic links as links in workflow diffs ([#729](https://github.com/reanahub/reana-workflow-controller/issues/729)) ([539d6ce](https://github.com/reanahub/reana-workflow-controller/commit/539d6ceada7ce579b998720314e22cd374bb9357))
* **rest:** correct response when fetching workflow logs by steps ([#660](https://github.com/reanahub/reana-workflow-controller/issues/660)) ([9880f76](https://github.com/reanahub/reana-workflow-controller/commit/9880f76ee8dc8dd37867a00b7174f4fa60c3ab47)), refs [#659](https://github.com/reanahub/reana-workflow-controller/issues/659)
* **rest:** detect session status from the pod state ([#611](https://github.com/reanahub/reana-workflow-controller/issues/611)) ([907459b](https://github.com/reanahub/reana-workflow-controller/commit/907459b75ee9aaa9ef028f641e14d1f875b7729a))
* **rest:** download large directories without exhausting memory ([#724](https://github.com/reanahub/reana-workflow-controller/issues/724)) ([292883f](https://github.com/reanahub/reana-workflow-controller/commit/292883fca9ea9f0d37348ef94f7d600c44db2220))
* **rest:** hide HTCondor file-transfer directories ([#701](https://github.com/reanahub/reana-workflow-controller/issues/701)) ([4556719](https://github.com/reanahub/reana-workflow-controller/commit/4556719b9a306cf150afb17e7e4d7372cd663eef))
* **rest:** hide workflows whose share has expired ([#711](https://github.com/reanahub/reana-workflow-controller/issues/711)) ([ccff79d](https://github.com/reanahub/reana-workflow-controller/commit/ccff79d2362db9e5cfc4cb2b553ba3754c54d67f))
* **rest:** keep disk usage accurate on uploads and file deletions ([#757](https://github.com/reanahub/reana-workflow-controller/issues/757)) ([1617b6e](https://github.com/reanahub/reana-workflow-controller/commit/1617b6e6fc88de525f8cb02cf04e38e5dc91c7ed))
* **rest:** keep shared workspace until its last run is deleted ([#758](https://github.com/reanahub/reana-workflow-controller/issues/758)) ([4ed9a80](https://github.com/reanahub/reana-workflow-controller/commit/4ed9a807c8a470dcd54c90862cd057ed016408ed)), refs [#462](https://github.com/reanahub/reana-workflow-controller/issues/462)
* **rest:** refuse requests naming more than one user ([#726](https://github.com/reanahub/reana-workflow-controller/issues/726)) ([4768f66](https://github.com/reanahub/reana-workflow-controller/commit/4768f66b911f9ec19e81baa83268a8204749983c))
* **rest:** refuse to start workflows deleted meanwhile ([#757](https://github.com/reanahub/reana-workflow-controller/issues/757)) ([5ce0a2f](https://github.com/reanahub/reana-workflow-controller/commit/5ce0a2f04fd4621cfcac71e46f96a481181cba14))
* **rest:** report failed workflow stop requests ([#752](https://github.com/reanahub/reana-workflow-controller/issues/752)) ([ed5b9d1](https://github.com/reanahub/reana-workflow-controller/commit/ed5b9d17c7bfefa06544b5d77f4136165237571b))
* **rest:** report unknown workspace sizes as null ([#739](https://github.com/reanahub/reana-workflow-controller/issues/739)) ([25d27e0](https://github.com/reanahub/reana-workflow-controller/commit/25d27e0bf0b2a1532cfcceebd0c6cccdd0531d30)), refs [#466](https://github.com/reanahub/reana-workflow-controller/issues/466)
* **rest:** report when workspace comparisons are incomplete ([#747](https://github.com/reanahub/reana-workflow-controller/issues/747)) ([5d9b4b0](https://github.com/reanahub/reana-workflow-controller/commit/5d9b4b026bf27f9d1b4ab5809c2faef564f1e3d0)), refs [#746](https://github.com/reanahub/reana-workflow-controller/issues/746)
* **rest:** return specification diff hunk headers as plain lines ([#748](https://github.com/reanahub/reana-workflow-controller/issues/748)) ([c1bdb75](https://github.com/reanahub/reana-workflow-controller/commit/c1bdb756e187060df0bf44c0c62221ebc5b03cee))
* **rest:** return workflow diffs as structured JSON ([#745](https://github.com/reanahub/reana-workflow-controller/issues/745)) ([948119d](https://github.com/reanahub/reana-workflow-controller/commit/948119deed890f34a16cd6fa28bb2d2038d22fac)), refs [#742](https://github.com/reanahub/reana-workflow-controller/issues/742)
* **rest:** return workflow logs as structured JSON ([#750](https://github.com/reanahub/reana-workflow-controller/issues/750)) ([1dc3ef2](https://github.com/reanahub/reana-workflow-controller/commit/1dc3ef20d5eeaa9ba92d1c8f7b2b09e4004bebda)), refs [#743](https://github.com/reanahub/reana-workflow-controller/issues/743)
* **rest:** serialise workflow starts, sessions and deletions ([#758](https://github.com/reanahub/reana-workflow-controller/issues/758)) ([908f10b](https://github.com/reanahub/reana-workflow-controller/commit/908f10b7b8923b62c51fd959ef83e4dca2d40d48)), refs [#437](https://github.com/reanahub/reana-workflow-controller/issues/437) [#638](https://github.com/reanahub/reana-workflow-controller/issues/638)
* **rest:** stop jobs and Dask clusters of deleted workflows ([#758](https://github.com/reanahub/reana-workflow-controller/issues/758)) ([e2bacb4](https://github.com/reanahub/reana-workflow-controller/commit/e2bacb46621f965b9052d5971e7738a6e45ee7d5)), refs [#437](https://github.com/reanahub/reana-workflow-controller/issues/437) [#638](https://github.com/reanahub/reana-workflow-controller/issues/638)
* **rest:** treat the same files as equal in workspace diffs ([#749](https://github.com/reanahub/reana-workflow-controller/issues/749)) ([43aee29](https://github.com/reanahub/reana-workflow-controller/commit/43aee29bae2ba3a2719cc656788256767757f101))
* **validation:** mount shared volume read-only in validator pods ([#716](https://github.com/reanahub/reana-workflow-controller/issues/716)) ([33edb81](https://github.com/reanahub/reana-workflow-controller/commit/33edb8164de565fb0d5ba43b0ca1e6b071f9f1d5)), refs [#715](https://github.com/reanahub/reana-workflow-controller/issues/715)
* **validation:** run validator pods on runtime batch nodes ([#718](https://github.com/reanahub/reana-workflow-controller/issues/718)) ([f541b25](https://github.com/reanahub/reana-workflow-controller/commit/f541b25a1a360936820db1527b595f7fc744fc2d)), refs [#717](https://github.com/reanahub/reana-workflow-controller/issues/717)


### Performance improvements

* **rest:** return workflow status without job logs ([#744](https://github.com/reanahub/reana-workflow-controller/issues/744)) ([6e1edeb](https://github.com/reanahub/reana-workflow-controller/commit/6e1edeb92c838c6ee7f97795fdf2c21f196dc5ee)), refs [#741](https://github.com/reanahub/reana-workflow-controller/issues/741)


### Code refactoring

* **dask:** use central function for Dask K8s component names ([#613](https://github.com/reanahub/reana-workflow-controller/issues/613)) ([f252098](https://github.com/reanahub/reana-workflow-controller/commit/f252098250257ea9d513b9c7c850cfdca97aa39c))
* **pytest:** drop pytest-reana for reana-commons[tests] ([#681](https://github.com/reanahub/reana-workflow-controller/issues/681)) ([99f9d86](https://github.com/reanahub/reana-workflow-controller/commit/99f9d86a6e1947dd8b55bd23f875d083d74f5291))
* **rest:** adapt to non-dynamic relationships ([#679](https://github.com/reanahub/reana-workflow-controller/issues/679)) ([9b15870](https://github.com/reanahub/reana-workflow-controller/commit/9b158702893d1af4747b8a5291b12a185c670273))


### Code style

* **python:** adapt code base to the new black version ([#670](https://github.com/reanahub/reana-workflow-controller/issues/670)) ([e2cdbad](https://github.com/reanahub/reana-workflow-controller/commit/e2cdbadbe13aaeaae7b7d36fa8e1a0a1ef0e8c70))


### Continuous integration

* **actions:** upgrade GitHub actions to latest versions ([#735](https://github.com/reanahub/reana-workflow-controller/issues/735)) ([7e7f465](https://github.com/reanahub/reana-workflow-controller/commit/7e7f4650628ef7b64dbe4543545e0f0e804f1cdb))
* **commitlint:** consider commit body full stop as warning ([#643](https://github.com/reanahub/reana-workflow-controller/issues/643)) ([c8a6540](https://github.com/reanahub/reana-workflow-controller/commit/c8a6540bb2b2d9b4502d3350ff5dfe570ab38487))
* **commitlint:** consider commit body full stop as warning ([#643](https://github.com/reanahub/reana-workflow-controller/issues/643)) ([ee9210e](https://github.com/reanahub/reana-workflow-controller/commit/ee9210e4ecc834d79c721ac68dd99427ef206b78))
* **commitlint:** fix local running of commit linter on macOS ([#656](https://github.com/reanahub/reana-workflow-controller/issues/656)) ([d939f25](https://github.com/reanahub/reana-workflow-controller/commit/d939f2517f995e2dde8ad0737290f517bad19429))
* **docker:** remove unused image release job ([#734](https://github.com/reanahub/reana-workflow-controller/issues/734)) ([ce03f8e](https://github.com/reanahub/reana-workflow-controller/commit/ce03f8ef7dc5faec65b497ac53eb065bc5174c21))
* **jsonlint:** add JSON linting ([#655](https://github.com/reanahub/reana-workflow-controller/issues/655)) ([f095249](https://github.com/reanahub/reana-workflow-controller/commit/f0952492779267cda3511139ef7f0fb081e300b8))
* **markdownlint:** add Markdown linting ([#655](https://github.com/reanahub/reana-workflow-controller/issues/655)) ([d9e6442](https://github.com/reanahub/reana-workflow-controller/commit/d9e64423219f4936796fb6762a3b79d88ae48f6b))
* **markdownlint:** less permissive global configuration ([#672](https://github.com/reanahub/reana-workflow-controller/issues/672)) ([ce03f12](https://github.com/reanahub/reana-workflow-controller/commit/ce03f1250b0bf77d1d501ce2dfbaadaf98d61436))
* **prettier:** add Prettier code formatting checks ([#655](https://github.com/reanahub/reana-workflow-controller/issues/655)) ([2c339b7](https://github.com/reanahub/reana-workflow-controller/commit/2c339b7feb6d7d5dea1e658ae7fb63872076082f))
* **pytest:** move to PostgreSQL 18.6 ([#704](https://github.com/reanahub/reana-workflow-controller/issues/704)) ([d9007a8](https://github.com/reanahub/reana-workflow-controller/commit/d9007a87972706d75ca1f11b973e57b8112f1146))
* **release-please:** upgrade action to v5 ([#697](https://github.com/reanahub/reana-workflow-controller/issues/697)) ([cec9326](https://github.com/reanahub/reana-workflow-controller/commit/cec9326d63ec29d885e80323b6a8b9a0038334b7))
* **run-tests:** add usage help and refactor options ([#672](https://github.com/reanahub/reana-workflow-controller/issues/672)) ([e4495aa](https://github.com/reanahub/reana-workflow-controller/commit/e4495aa3f71544e2e63a357a6da0db243169d606))
* **run-tests:** improve old DB container cleanup ([#678](https://github.com/reanahub/reana-workflow-controller/issues/678)) ([2ac3c32](https://github.com/reanahub/reana-workflow-controller/commit/2ac3c32633792a9ab0c4cebf54d4fb9d5e6b470a))
* **run-tests:** use clear headings and highlight errors ([#738](https://github.com/reanahub/reana-workflow-controller/issues/738)) ([afe66bb](https://github.com/reanahub/reana-workflow-controller/commit/afe66bb2cbeafe16d98fec106e2044dc85ccfee2))
* **runners:** upgrade CI runners to Ubuntu 22.04 ([#647](https://github.com/reanahub/reana-workflow-controller/issues/647)) ([c8a6540](https://github.com/reanahub/reana-workflow-controller/commit/c8a6540bb2b2d9b4502d3350ff5dfe570ab38487))
* **runners:** upgrade CI runners to Ubuntu 22.04 ([#647](https://github.com/reanahub/reana-workflow-controller/issues/647)) ([2b004ce](https://github.com/reanahub/reana-workflow-controller/commit/2b004ce78456a31f398bbd9deb43b52f028f2d3a))
* **shfmt:** add shfmt code formatting checks ([#654](https://github.com/reanahub/reana-workflow-controller/issues/654)) ([992506f](https://github.com/reanahub/reana-workflow-controller/commit/992506fc9386134e996917612e9e1abd2211ea1e)), refs [#652](https://github.com/reanahub/reana-workflow-controller/issues/652)
* **yamllint:** add YAML linting ([#655](https://github.com/reanahub/reana-workflow-controller/issues/655)) ([0e1837d](https://github.com/reanahub/reana-workflow-controller/commit/0e1837dc3b7a42dbc9b71a5a59c5e6fd15569056))

## [0.9.4](https://github.com/reanahub/reana-workflow-controller/compare/0.9.3...0.9.4) (2024-11-29)

### Build

* **docker:** pin setuptools 70 ([#601](https://github.com/reanahub/reana-workflow-controller/issues/601)) ([be6a388](https://github.com/reanahub/reana-workflow-controller/commit/be6a3885f4f2e84ca77c7e09a89e5f2f06185452))
* **python:** bump shared REANA packages as of 2024-11-28 ([#620](https://github.com/reanahub/reana-workflow-controller/issues/620)) ([179fa89](https://github.com/reanahub/reana-workflow-controller/commit/179fa89ccc4a5e77fca9efa403f4ad2003b40db3))

### Features

* **config:** upgrade to Jupyter SciPy 7.2.2 notebook ([#614](https://github.com/reanahub/reana-workflow-controller/issues/614)) ([72f0c4c](https://github.com/reanahub/reana-workflow-controller/commit/72f0c4c69759c8abf1d67c735232e5b6c033d504))
* **helm:** allow cluster administrator to configure ingress host ([#588](https://github.com/reanahub/reana-workflow-controller/issues/588)) ([a7c9c85](https://github.com/reanahub/reana-workflow-controller/commit/a7c9c851277f3ca191c073fdc6c6d5d4149a95e8))
* **sessions:** expose user secrets in interactive sessions ([#591](https://github.com/reanahub/reana-workflow-controller/issues/591)) ([784efee](https://github.com/reanahub/reana-workflow-controller/commit/784efee4be8b4a9785d03d3d05b00f3da2b455c2))

### Bug fixes

* **config:** read secret key from env ([#615](https://github.com/reanahub/reana-workflow-controller/issues/615)) ([7df1279](https://github.com/reanahub/reana-workflow-controller/commit/7df1279f45e0981a06c3af705873c4d1d797404d))
* **manager:** avoid privilege escalation in Kubernetes jobs ([#615](https://github.com/reanahub/reana-workflow-controller/issues/615)) ([24563e5](https://github.com/reanahub/reana-workflow-controller/commit/24563e568044e29d4399f78d8c081d144f116761))
* **manager:** pass RabbitMQ connection details to workflow engine ([#615](https://github.com/reanahub/reana-workflow-controller/issues/615)) ([cf4ee73](https://github.com/reanahub/reana-workflow-controller/commit/cf4ee734788da33f15a80e1fc1f0b3233ea5a007))
* **set_workflow_status:** validate endpoint arguments ([#589](https://github.com/reanahub/reana-workflow-controller/issues/589)) ([5945d7f](https://github.com/reanahub/reana-workflow-controller/commit/5945d7fca095531b3601e551c527457f9413643c))

## [0.9.3](https://github.com/reanahub/reana-workflow-controller/compare/0.9.2...0.9.3) (2024-03-04)

### Build

* **docker:** non-editable submodules in "latest" mode ([#551](https://github.com/reanahub/reana-workflow-controller/issues/551)) ([af74d0b](https://github.com/reanahub/reana-workflow-controller/commit/af74d0b887d02109ce96c91ef8fdf99e4eb4ff34))
* **python:** bump all required packages as of 2024-03-04 ([#574](https://github.com/reanahub/reana-workflow-controller/issues/574)) ([1373f4c](https://github.com/reanahub/reana-workflow-controller/commit/1373f4c3ea9480cc7ccb05ab12fc62a029e1f792))
* **python:** bump shared REANA packages as of 2024-03-04 ([#574](https://github.com/reanahub/reana-workflow-controller/issues/574)) ([e31d903](https://github.com/reanahub/reana-workflow-controller/commit/e31d9038280a68ff84595caa64f010a4f25fc63a))

### Features

* **manager:** call shutdown endpoint before workflow stop ([#559](https://github.com/reanahub/reana-workflow-controller/issues/559)) ([719fa37](https://github.com/reanahub/reana-workflow-controller/commit/719fa370839dd29ce8071b2d1e203ff37c5ff4f1))
* **manager:** increase termination period of run-batch pods ([#572](https://github.com/reanahub/reana-workflow-controller/issues/572)) ([f05096a](https://github.com/reanahub/reana-workflow-controller/commit/f05096ac7d5c6e7a535772966ccbbb2e07a325ef))
* **manager:** pass custom env variables to job controller ([#571](https://github.com/reanahub/reana-workflow-controller/issues/571)) ([646f071](https://github.com/reanahub/reana-workflow-controller/commit/646f071feb61c7b901cc8979b02bc846a3f0a343))
* **manager:** pass custom env variables to workflow engines ([#571](https://github.com/reanahub/reana-workflow-controller/issues/571)) ([cb9369b](https://github.com/reanahub/reana-workflow-controller/commit/cb9369bb3ca6beb70d0693fef277df1958121169))

### Bug fixes

* **manager:** graceful shutdown of job-controller ([#559](https://github.com/reanahub/reana-workflow-controller/issues/559)) ([817b019](https://github.com/reanahub/reana-workflow-controller/commit/817b019b3745862436e99570c10c6d8ea35533f4))
* **manager:** use valid group name when calling `groupadd` ([#566](https://github.com/reanahub/reana-workflow-controller/issues/566)) ([73a9929](https://github.com/reanahub/reana-workflow-controller/commit/73a9929a742e18a482824c2ca9a7c52f1f46227e)), closes [#561](https://github.com/reanahub/reana-workflow-controller/issues/561)
* **stop:** store engine logs of stopped workflow ([#563](https://github.com/reanahub/reana-workflow-controller/issues/563)) ([199c163](https://github.com/reanahub/reana-workflow-controller/commit/199c16313d97932f80080585a0c617b6b0e3a78d)), closes [#560](https://github.com/reanahub/reana-workflow-controller/issues/560)

### Code refactoring

* **consumer:** do not update status of jobs ([#559](https://github.com/reanahub/reana-workflow-controller/issues/559)) ([5992034](https://github.com/reanahub/reana-workflow-controller/commit/599203403576784f6efabd158df7282431265cdc))
* **docs:** move from reST to Markdown ([#567](https://github.com/reanahub/reana-workflow-controller/issues/567)) ([4fbdb74](https://github.com/reanahub/reana-workflow-controller/commit/4fbdb74a5351155b7e0ac4ac97114a8fa3ec60f5))

### Code style

* **black:** format with black v24 ([#564](https://github.com/reanahub/reana-workflow-controller/issues/564)) ([2329437](https://github.com/reanahub/reana-workflow-controller/commit/23294373b384e19280c00f3116100816e7277e40))

### Continuous integration

* **commitlint:** addition of commit message linter ([#555](https://github.com/reanahub/reana-workflow-controller/issues/555)) ([b9df20a](https://github.com/reanahub/reana-workflow-controller/commit/b9df20a78d36b6fb664fc69127ace5d9cdd73830))
* **commitlint:** allow release commit style ([#575](https://github.com/reanahub/reana-workflow-controller/issues/575)) ([b013d49](https://github.com/reanahub/reana-workflow-controller/commit/b013d49e61b372b9ac4f8a9f1e7ceafae64295f1))
* **commitlint:** check for the presence of concrete PR number ([#562](https://github.com/reanahub/reana-workflow-controller/issues/562)) ([4b8f539](https://github.com/reanahub/reana-workflow-controller/commit/4b8f53909d281dcd2445833544c4107c8ebd1d81))
* **pytest:** move to PostgreSQL 14.10 ([#568](https://github.com/reanahub/reana-workflow-controller/issues/568)) ([9b6bfa0](https://github.com/reanahub/reana-workflow-controller/commit/9b6bfa0b5057d849f8667ee0642765150e2b52d9))
* **release-please:** initial configuration ([#555](https://github.com/reanahub/reana-workflow-controller/issues/555)) ([672083d](https://github.com/reanahub/reana-workflow-controller/commit/672083de4c943a1c32b0a093542919b72102b491))
* **release-please:** update version in Dockerfile/OpenAPI specs ([#558](https://github.com/reanahub/reana-workflow-controller/issues/558)) ([4be8086](https://github.com/reanahub/reana-workflow-controller/commit/4be8086874b1eb7e355a75ef0e79467b0a9db875))
* **shellcheck:** fix exit code propagation ([#562](https://github.com/reanahub/reana-workflow-controller/issues/562)) ([c5d4982](https://github.com/reanahub/reana-workflow-controller/commit/c5d498299f8524f016f4e8c33c9ac0e90b644cb7))

### Documentation

* **authors:** complete list of contributors ([#570](https://github.com/reanahub/reana-workflow-controller/issues/570)) ([08ab9a3](https://github.com/reanahub/reana-workflow-controller/commit/08ab9a3358ee8b027a62e1a528f7e135a676b55a))

## 0.9.2 (2023-12-12)

* Adds automated multi-platform container image building for amd64 and arm64 architectures.
* Adds metadata labels to Dockerfile.
* Changes CVMFS support to allow users to automatically mount any available repository.
* Changes how pagination is performed in order to avoid counting twice the total number of records.
* Changes the workflow deletion endpoint to return a different and more appropriate message when deleting all the runs of a workflow.
* Fixes job status consumer exception while attempting to fetch workflow engine logs for workflows that were not successfully scheduled.
* Fixes runtime uWSGI warning by rebuilding uWSGI with the PCRE support.

## 0.9.1 (2023-09-27)

* Adds the timestamp of when the workflow was stopped (`run_stopped_at`) to the workflow list and the workflow status endpoints.
* Adds PDF files to the list of file types that can be previewed from the web interface.
* Changes the deletion of a workflow to automatically delete an open interactive session attached to its workspace.
* Changes the k8s specification for interactive session pods to include labels for improved subset selection of objects.
* Changes the k8s specification for interactive session ingress resource to include annotations.
* Changes uWSGI configuration to increase buffer size, add vacuum option, etc.
* Fixes job status inconsistency when stopping a workflow by setting the job statuses to `stopped` for any running jobs.
* Fixes job status consumer to correctly rollback the database transaction when an error occurs.
* Fixes uWSGI memory consumption on systems with very high allowed number of open files.
* Fixes uWSGI and `consume-job-queue` command to gracefully stop when being terminated.
* Fixes container image names to be Podman-compatible.

## 0.9.0 (2023-01-19)

* Adds the remote origin of workflows submitted via Launch-on-REANA (`launcher_url`) to the workflow list endpoint.
* Adds support for Kerberos authentication for workflow orchestration.
* Adds the `REANA_WORKSPACE` environment variable to jupyter notebooks and terminals.
* Adds option to sort workflows by most disk and cpu quota usage to the workflow list endpoint.
* Adds support for specifying and listing workspace file retention rules.
* Changes workflow list endpoint to add the possibility to filter by workflow ID.
* Changes the deployment of interactive sessions to use `networking/v1` Kubernetes API.
* Changes default consumer prefetch count to handle 10 messages instead of 200 in order to reduce the probability of 406 PRECONDITION errors on message acknowledgement.
* Changes to Flask v2.
* Changes job status consumer to improve logging for not-alive workflows.
* Changes the deletion of a workflow to also update the user disk quota usage if the workspace is deleted.
* Changes the CWD of jupyter's terminals to the directory of the workflow's workspace.
* Changes the k8s specification of interactive sessions' pods to remove the environment variables used for service discovery.
* Changes GitLab integration to use `reana` as pipeline name instead of `default` when setting status of a commit.
* Changes the deletion of a workflow to always remove the workflow's workspace and to fail if the request is asking not to delete the workspace.
* Changes the `move_files` endpoint to allow moving files while a workflow is running.
* Changes the deployment of interactive sessions to improve security by not automounting the Kubernetes service account token.
* Changes workspace file management commands to use common utility functions present in reana-commons.
* Changes to PostgreSQL 12.13.
* Changes the deployment of job-controller to avoid unnecessarily mounting the database's directory.
* Changes the base image of the component to Ubuntu 20.04 LTS and reduces final Docker image size by removing build-time dependencies.
* Fixes the download of files by changing the default MIME type to `application/octet-stream`.
* Fixes the workflow list endpoint to correctly parse the boolean parameters `include_progress`, `include_workspace_size` and `include_retention_rules`.
* Fixes Kerberos authentication for long-running workflows by renewing the Kerberos ticket periodically.
* Fixes job status consumer by discarding invalid job IDs.

## 0.8.2 (2022-10-06)

* Fixes `delete --include-all-runs` functionality to delete only workflow owner's past runs.

## 0.8.1 (2022-02-07)

* Adds configuration environment variable to set default timeout for user's jobs for the Kubernetes compute backend (`REANA_KUBERNETES_JOBS_TIMEOUT_LIMIT`).
* Adds configuration environment variable to set maximum custom timeout limit that users can assign to their jobs for the Kubernetes compute backend (`REANA_KUBERNETES_JOBS_MAX_USER_TIMEOUT_LIMIT`).

## 0.8.0 (2021-11-22)

* Adds users quota accounting.
* Adds new job properties `started_at` and `finished_at` to the `/logs` endpoint.
* Adds configuration environment variable to limit the number of messages received in the job status consumer (`prefetch_count`).
* Adds file search capabilities to the workflow workspace endpoint.
* Adds Snakemake workflow engine support.
* Adds support for custom workflow workspace path.
* Changes to PostgreSQL 12.8.
* Changes workflow run manager to query the specific workflow engine during pod deletion.
* Fixes workflow list endpoint query logic to improve optimization.

## 0.7.4 (2021-07-05)

* Changes internal dependencies.

## 0.7.3 (2021-04-28)

* Adds configuration environment variable to set job memory limits for the Kubernetes compute backend (`REANA_KUBERNETES_JOBS_MEMORY_LIMIT`).
* Adds configuration environment variable to set maximum custom memory limits that users can assign to their job containers for the Kubernetes compute backend (`REANA_KUBERNETES_JOBS_MAX_USER_MEMORY_LIMIT`).
* Adds support for listing files using glob patterns.
* Adds support for glob patterns and directory downloads, packaging files into a zip.

## 0.7.2 (2021-03-17)

* Adds new configuration to toggle Kubernetes user jobs clean up.
* Fixes `job-status-consumer` exception detection for better resilience.

## 0.7.1 (2021-02-03)

* Fixes minor code warnings.
* Changes CI system to include Python flake8 and Dockerfile hadolint checkers.

## 0.7.0 (2020-10-20)

* Adds possibility to restart workflows.
* Adds exposure of workflow engines logs.
* Adds possibility to pass workflow operational options.
* Adds progress report information on workflow list response.
* Adds code mount on dev mode in workflow engines and job controller.
* Adds preview flag to file download endpoint.
* Fixes deletion of workflows in queued state.
* Fixes CVMFS availability for interactive sessions.
* Fixes jobs status update.
* Fixes response on close interactive session action.
* Changes runtime component creation to use centrally configured namespace from REANA-Commons.
* Changes workflow engine pod labelling for better traceability.
* Changes logs endpoint to provide richer information.
* Changes git clone depth when retrieving GitLab projects.
* Changes REANA submodule installation in editable mode for live code updates for developers.
* Changes base image to use Python 3.8.
* Changes code formatting to respect `black` coding style.
* Changes documentation to single-page layout.

## 0.6.1 (2020-05-25)

* Upgrades REANA-Commons package using latest Kubernetes client version.

## 0.6.0 (2019-12-20)

* Modifies the batch workflow run creation, including an instance of
  REANA-Job-Controller running alongside with the workflow engine (sidecar
  pattern). Only DB and workflow worksapce are mounted.
* Refactors volume mounts using `reana-commons` base.
* Provides user secrets to the job controller.
* Extends workflow APIs for GitLab integration.
* Allows stream file uploads.

## 0.5.0 (2019-04-23)

* Adds support to create interactive sessions so the workspace can be explored
  and modified through a Jupyter notebook.
* Creates workflow engine instances on demand for each user and makes CVMFS
  available inside of them.
* Adds new endpoint to compare two workflows. The output is a `git` like
  diff which can be configured to show differences at metadata level,
  workspace level or both.
* Adds new endpoint to delete workflows including the stopped ones.
* Adds new endpoints to delete and move files whithin the workspace.
  The deletion can be also done recursively with a wildcard.
* Adds new endpoint which returns workflow parameters.
* Adds new endpoint to query the disk usage of a given workspace.
* Makes docker image slimmer by using `python:3.6-slim`.
* Centralises log level and log format configuration.

## 0.4.0 (2018-11-06)

* Improves AMQP re-connection handling. Switches from `pika` to `kombu`.
* Improves REST API documentation rendering.
* Changes license to MIT.

## 0.3.2 (2018-09-25)

* Modifies job input identification process for caching purposes, adding compatibility
  with CephFS storage volumes.

## 0.3.1 (2018-09-07)

* Harmonises date and time outputs amongst various REST API endpoints.
* Separates workflow parameters and engine parameters when running Serial
  workflows.
* Pins REANA-Commons and REANA-DB dependencies.

## 0.3.0 (2018-08-10)

* Adds support for
  [Serial workflows](http://reana-workflow-engine-serial.readthedocs.io/en/latest/).
* Tracks progress of workflow runs.
* Adds uwsgi for production deployments.
* Allows downloading of any file from a workflow workspace.

## 0.2.0 (2018-04-19)

* Adds support for Common Workflow Language workflows.
* Adds support for specifying workflow names in REST API requests.
* Adds sequential incrementing of workflow run numbers.
* Adds support for nested inputs and runtime code directory uploads.
* Improves error messages and information.
* Prevents multiple starts of the same workflow.

## 0.1.0 (2018-01-30)

* Initial public release.
