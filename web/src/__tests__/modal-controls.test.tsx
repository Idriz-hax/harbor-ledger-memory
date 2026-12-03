import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { ThemeProvider } from '@mui/material/styles'
import { DEFAULT_PRESET, makeAppTheme } from '../appTheme'
import { AppButton, AppCheckboxField, AppIconButton, AppSelect, AppTextField } from '../components/ui/ModalControls'
import { UtilityDialog } from '../components/ui/UtilityDialog'

const renderUI = (ui: React.ReactNode) => render(<ThemeProvider theme={makeAppTheme(DEFAULT_PRESET)}>{ui}</ThemeProvider>)
it('names icon actions and exposes tooltip on keyboard focus', async () => {
  const user = userEvent.setup()
  renderUI(<AppIconButton label="Retry activity" icon={<span aria-hidden="true">↻</span>} />)
  const button = screen.getByRole('button', { name: 'Retry activity' })
  expect(button).toHaveAttribute('title', 'Retry activity')
  await user.tab()
  expect(button).toHaveFocus()
  expect(await screen.findByRole('tooltip')).toHaveTextContent('Retry activity')
})
it('shows text button labels and forwards disabled and variant props', () => {
  renderUI(<AppButton disabled variant="outlined">Retry activity</AppButton>)
  expect(screen.getByRole('button', { name: 'Retry activity' })).toBeDisabled()
  expect(screen.getByRole('button', { name: 'Retry activity' })).toHaveClass('MuiButton-outlined')
})
it('preserves text field semantics', () => {
  renderUI(<AppTextField label="Token name" value="opencode" helperText="Required" disabled />)
  expect(screen.getByRole('textbox', { name: 'Token name' })).toBeDisabled()
  expect(screen.getByText('Required')).toBeInTheDocument()
})
it('preserves native select values', async () => {
  renderUI(<AppSelect native inputProps={{ 'aria-label': 'Permission for AI' }} value="read" onChange={() => {}}><option value="read">read only</option></AppSelect>)
  expect(screen.getByRole('combobox', { name: 'Permission for AI' })).toHaveValue('read')
})
it('associates checkbox labels and dialog title', async () => {
  renderUI(<AppCheckboxField label="Approve own proposals" checked onChange={() => {}} />)
  expect(screen.getByRole('checkbox', { name: 'Approve own proposals' })).toBeChecked()
  renderUI(<UtilityDialog open title="Clear memory state?" titleId="clear-title" onClose={() => {}}><p>Remove pins?</p></UtilityDialog>)
  expect(screen.getByRole('dialog', { name: 'Clear memory state?' })).toHaveTextContent('Remove pins?')
})
import { expect, it } from 'vitest'
