// PLACEHOLDERS ONLY. Copy to a private, untracked file before editing. No IDs or secrets belong here.
using './main.bicep'

param namePrefix = '<3-10 lowercase letters/digits>'
param location = 'uksouth'
param dailyCapGb = 1
param logRetentionDays = 30
param pythonVersion = '3.12'
param coordinatorMaxInstances = 40
param workerMaxInstances = 40
param enableStorageDiagnostics = true
param tags = {
  workload: 'redact-enterprise-pilot'
  owner: '<owner or team placeholder>'
  costCentre: '<cost centre placeholder>'
  status: 'draft-review-only'
}
