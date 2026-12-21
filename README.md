# vECU - simulation CAN avec firmware

| Dossier | Contenu |
|---|---|
| `vecu_restbus/` | restbus (simulation des autres ECU), lecture DBC / KMatrix |
| `vecu_can_integration/` | Lambdas, conteneur ECS `can-sim`, Terraform, interface, buildspecs |
| `firmware/vecu_bsw_sim/` | firmware : code Simulink + RTE généré + BSW simulée + CanDrv virtuel (+ `cloud/GUIDE_AWS.md`) |
| `buildspec.yml` | construit et pousse l'image du conteneur dans ECR (copie de `vecu_can_integration/buildspec_image.yml`) |
