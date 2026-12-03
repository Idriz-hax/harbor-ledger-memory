import type { ReactNode } from 'react'
import IconButton, { type IconButtonProps } from '@mui/material/IconButton'
import Button, { type ButtonProps } from '@mui/material/Button'
import TextField, { type TextFieldProps } from '@mui/material/TextField'
import Select, { type SelectProps } from '@mui/material/Select'
import Checkbox, { type CheckboxProps } from '@mui/material/Checkbox'
import FormControlLabel from '@mui/material/FormControlLabel'
import Tooltip from '@mui/material/Tooltip'

export function AppIconButton({ label, icon, ...props }: Omit<IconButtonProps, 'aria-label' | 'children'> & { label: string; icon: ReactNode }) {
  return <Tooltip title={label}><span><IconButton {...props} type={props.type ?? 'button'} title={label} aria-label={label} aria-busy={props['aria-busy']} sx={{ width: 44, height: 44, minWidth: 44, minHeight: 44, ...props.sx }}>{icon}</IconButton></span></Tooltip>
}
export function AppButton(props: ButtonProps) { return <Button {...props} type={props.type ?? 'button'} sx={{ minHeight: 44, ...props.sx }} /> }
export function AppTextField(props: TextFieldProps) { return <TextField size="small" {...props} /> }
export function AppSelect(props: SelectProps) { return <Select size="small" {...props} /> }
export function AppCheckboxField({ label, ...props }: CheckboxProps & { label: string }) { return <FormControlLabel control={<Checkbox {...props} />} label={label} /> }
