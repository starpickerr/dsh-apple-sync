import { execFileSync } from 'node:child_process'
import { copyFile, cp, mkdir, mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'

if (process.platform === 'darwin') {
  const directory = fileURLToPath(new URL('../python/apple_sync/', import.meta.url))
  const source = join(directory, 'native')
  const temporary = await mkdtemp(join(tmpdir(), 'alcor-eventkit-build-'))
  const app = join(temporary, 'Alcor Apple Sync.app')
  const executable = join(app, 'Contents/MacOS/AlcorCalendarBridge')
  const helpers = ['OccurrenceIdentity.swift', 'ScanWindows.swift', 'ReminderBridge.swift', 'ReminderFields.swift']
  try {
    // Compile one stable snapshot outside the synced workspace.
    for (const name of ['Info.plist', ...helpers]) await copyFile(join(source, name), join(temporary, name))
    await mkdir(join(app, 'Contents/MacOS'), { recursive: true })
    await copyFile(join(temporary, 'Info.plist'), join(app, 'Contents/Info.plist'))
    await copyFile(join(source, 'CalendarBridge.swift'), join(temporary, 'main.swift'))
    const env = { ...process.env, DEVELOPER_DIR: process.env.DEVELOPER_DIR || '/Library/Developer/CommandLineTools' }
    const sdk = execFileSync('/usr/bin/xcrun', ['--sdk', 'macosx', '--show-sdk-path'], { env, encoding: 'utf8' }).trim()
    function buildUniversal(output, args) {
      const slices = ['arm64', 'x86_64'].map(arch => {
        const slice = join(temporary, arch)
        execFileSync('/usr/bin/swiftc', ['-O', '-sdk', sdk, '-target', arch + '-apple-macosx13.0',
          ...args, '-o', slice], { stdio: 'inherit', env })
        return slice
      })
      execFileSync('/usr/bin/lipo', ['-create', ...slices, '-output', output])
    }
    buildUniversal(executable, ['-framework', 'EventKit',
      '-Xlinker', '-sectcreate', '-Xlinker', '__TEXT', '-Xlinker', '__info_plist', '-Xlinker', join(temporary, 'Info.plist'),
      join(temporary, 'main.swift'), ...helpers.map(name => join(temporary, name))])
    execFileSync('/usr/bin/xattr', ['-cr', app])
    execFileSync('/usr/bin/codesign', ['--force', '--sign', '-', app], { stdio: 'inherit' })
    execFileSync('/usr/bin/codesign', ['--verify', '--strict', app])
    const destination = join(directory, 'Alcor Apple Sync.app')
    await rm(destination, { recursive: true, force: true })
    await cp(app, destination, { recursive: true })
    const confirm = join(temporary, 'AlcorConfirm')
    const confirmSource = fileURLToPath(new URL('../../dsh-alcor-secretary/packages/dsh-alcor-secretary/native/Confirm.swift', import.meta.url))
    buildUniversal(confirm, [confirmSource])
    execFileSync('/usr/bin/codesign', ['--sign', '-', '--force', confirm], { stdio: 'inherit' })
    execFileSync('/usr/bin/codesign', ['--verify', '--strict', confirm])
    const confirmDirectory = fileURLToPath(new URL('../native/', import.meta.url))
    await mkdir(confirmDirectory, { recursive: true })
    await copyFile(confirm, join(confirmDirectory, 'AlcorConfirm'))
  } finally { await rm(temporary, { recursive: true, force: true }) }
}
